"""
Media resolve API endpoint.

Core API for resolving social media URLs into direct download links.
"""

from contextlib import contextmanager
import inspect
import time
from typing import Literal, Optional

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from loguru import logger

from ..core.config import settings
from .deps import verify_api_key
from ..core.database import get_db, session_scope
from ..services.url_parser import url_parser
from ..services.video_resolver import VideoResolver, VideoResolverError
from ..services.providers.base import AudioNotAvailableError
from ..services.cache import CacheService
from ..services.translation.openai import (
    TranslationResult,
    TranslationService,
    TranslationStatus,
)

router = APIRouter(dependencies=[Depends(verify_api_key)])

# 平台已识别但 video_id 提取失败时，可凭原始 url 兜底的平台集合：
# 其降级链含吃 url 的端点（kuaishou web_share=share_text / instagram v2 code_or_url + v1 post_url /
# wechat_channels fetch_video_detail share_url），故无需 video_id 也能解析；不在此集合的平台
# （tiktok/youtube/xiaohongshu）仍按 400 处理。
# 抖音另由 use_hybrid 兜底，不在此列。（评审 Issue 5）
URL_FALLBACK_PLATFORMS = frozenset({"kuaishou", "instagram", "wechat_channels"})

# Shared service instances
_video_resolver: Optional[VideoResolver] = None
_translation_service: Optional[TranslationService] = None


def get_video_resolver() -> VideoResolver:
    """Get or create VideoResolver singleton."""
    global _video_resolver
    if _video_resolver is None:
        _video_resolver = VideoResolver()
    return _video_resolver


def get_translation_service() -> TranslationService:
    """Get or create TranslationService singleton."""
    global _translation_service
    if _translation_service is None:
        _translation_service = TranslationService()
    return _translation_service


class ResolveRequest(BaseModel):
    """Request body for /api/resolve endpoint."""

    url: str = Field(..., description="Social media video URL")
    translate: bool = Field(
        default=True, description="Whether to translate description to Chinese"
    )
    force_refresh: bool = Field(
        default=False, description="Skip cache and fetch fresh data"
    )
    download_mode: Literal["video", "audio"] = Field(
        default="video", description="Download intent"
    )
    quality: Optional[str] = Field(
        default=None,
        pattern=r"^\d+p$",
        description="Maximum requested video resolution, for example 720p",
    )

    @model_validator(mode="after")
    def reject_quality_for_audio(self):
        if self.download_mode == "audio" and self.quality is not None:
            raise ValueError("quality cannot be combined with download_mode=audio")
        return self


class VideoVariant(BaseModel):
    """A playable MP4 variant exposed for downstream stream selection."""

    url: str
    bitrate: Optional[int] = None
    width: int = 0
    height: int = 0
    quality: Optional[str] = None


class VideoInfoResponse(BaseModel):
    """Video info in the response."""

    platform: str
    video_id: str
    title: str
    description: str
    translated_description: Optional[str] = None
    translation_status: Optional[TranslationStatus] = None
    author_name: str
    author_id: str
    video_url: str
    media_type: Literal["video", "audio"] = "video"
    width: int
    height: int
    duration: Optional[int] = None
    quality: Optional[str] = None
    variants: Optional[list[VideoVariant]] = None
    view_count: Optional[int] = None
    like_count: Optional[int] = None
    comment_count: Optional[int] = None
    share_count: Optional[int] = None
    collect_count: Optional[int] = None
    create_time: Optional[str] = None
    publish_time: Optional[str] = None
    provider: Optional[str] = None


class ResolveResponse(BaseModel):
    """Response body for /api/resolve endpoint."""

    success: bool
    data: Optional[VideoInfoResponse] = None
    error: Optional[str] = None


def _get_db_override(http_request: Request):
    app_obj = getattr(http_request, "app", None)
    overrides = getattr(app_obj, "dependency_overrides", None)
    return overrides.get(get_db) if overrides else None


@contextmanager
def _resolve_db_session(db_override):
    """使用测试覆写的 get_db 或生产 session_scope 提供短生命期会话。"""
    if db_override is None:
        with session_scope() as db:
            yield db
        return

    provided = db_override()
    if not inspect.isgenerator(provided):
        try:
            yield provided
        except Exception:
            provided.rollback()
            raise
        return

    try:
        db = next(provided)
    except StopIteration as exc:
        raise RuntimeError("get_db override yielded no session") from exc
    try:
        yield db
    except BaseException as exc:
        try:
            db.rollback()
        except Exception:
            pass
        try:
            provided.throw(exc)
        except StopIteration:
            return
        raise
    else:
        try:
            next(provided)
        except StopIteration:
            pass
    finally:
        provided.close()


async def _run_db(db_override, fn, *args):
    """在工作线程的短生命期 DB 会话中执行同步数据库操作。"""
    def _call():
        with _resolve_db_session(db_override) as db:
            return fn(db, *args)

    return await anyio.to_thread.run_sync(_call)


def _insert_usage_log(db, log_data: dict, duration_ms: int) -> None:
    from ..models.usage_log import UsageLog

    db.add(
        UsageLog(
            platform=log_data["platform"],
            video_id=log_data["video_id"],
            provider=log_data["provider"],
            cache_hit=log_data["cache_hit"],
            success=log_data["success"],
            error_msg=log_data["error_msg"],
            duration_ms=duration_ms,
        )
    )
    db.commit()


@router.post("/resolve", response_model=ResolveResponse)
async def resolve_url(
    request: ResolveRequest,
    http_request: Request,
):
    """
    Resolve a social media URL into a direct download link with metadata.

    Supports: Douyin, TikTok, Kuaishou, YouTube, Xiaohongshu, Instagram, Pinterest,
    Facebook, WeChat Channels, X (Twitter).
    """
    original_url = request.url.strip()
    logger.info(f"Resolve request: {original_url}")

    # Usage tracking context
    start_time = time.monotonic()
    db_override = _get_db_override(http_request)
    log_data = {
        "platform": None,
        "video_id": None,
        "provider": None,
        "cache_hit": False,
        "success": False,
        "error_msg": None,
    }

    try:
        platform = None
        video_id = None
        use_hybrid = False  # 抖音入口兜底：拿不到 aweme_id 时改走 hybrid/video_data

        # Step 1: Resolve short URL if needed
        if url_parser.is_short_url(original_url):
            logger.info(f"Resolving short URL: {original_url}")
            resolved = await url_parser.resolve_short_url(original_url)
            if resolved:
                original_url = resolved
            elif url_parser.identify_platform(original_url) == "douyin":
                # 抖音短链展开失败：不 400，改走 hybrid（其内部自带短链展开）
                logger.info("Short URL expand failed, falling back to douyin hybrid")
                platform, use_hybrid = "douyin", True
            else:
                log_data["error_msg"] = "Failed to resolve short URL"
                raise HTTPException(
                    status_code=400,
                    detail="Failed to resolve short URL",
                )

        # Step 2: Parse URL to identify platform and video ID
        if not use_hybrid:
            platform, video_id = url_parser.parse_url(original_url)
            if platform == "douyin" and not video_id:
                # 抖音但 ID 提取失败（如新链接格式）：改走 hybrid 兜底
                logger.info("Douyin id extraction failed, falling back to hybrid")
                use_hybrid = True
            elif platform in URL_FALLBACK_PLATFORMS and not video_id:
                # 平台已识别但 ID 提取失败（如新链接格式）：不 400，放行让该平台降级链的
                # by_url 端点用原始 url 兜底（kuaishou web_share / instagram v1+v2）。
                # video_id 保持空，chain 的 build_params 改喂 original_url（评审 Issue 5）。
                logger.info(f"{platform} id extraction failed, falling back to by_url chain")
            elif not platform or not video_id:
                log_data["platform"] = platform
                log_data["error_msg"] = "Unsupported URL"
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported URL or could not extract video ID: {original_url}",
                )

        log_data["platform"] = platform
        log_data["video_id"] = video_id

        cache_quality = request.quality or ""
        translated_desc = None
        translation_result = TranslationResult(
            TranslationStatus.skipped_not_requested, None
        )

        # Step 3: Check cache（仅在已知 video_id 时；hybrid / by_url 兜底要解析后才拿到 id）
        if not use_hybrid and video_id and not request.force_refresh:
            cached_info, cached_translation = await _run_db(
                db_override,
                lambda db: CacheService(db).get_cached_video(
                    platform, video_id, request.download_mode, cache_quality
                ),
            )
            if cached_info:
                logger.info(f"Cache hit: {platform}:{video_id}")
                log_data["cache_hit"] = True
                log_data["success"] = True
                log_data["provider"] = cached_info.provider
                if request.translate:
                    translation = get_translation_service()
                    if translation.is_chinese(cached_info.description):
                        translation_result = TranslationResult(
                            TranslationStatus.skipped_chinese, None
                        )
                    elif cached_translation and translation.is_chinese(cached_translation):
                        translation_result = TranslationResult(
                            TranslationStatus.ok, cached_translation
                        )
                    else:
                        original_description = cached_info.description
                        translation_result = await translation.translate_to_chinese(
                            original_description
                        )
                        translated_desc = _translation_text(translation_result)
                        if translated_desc:
                            try:
                                await _run_db(
                                    db_override,
                                    lambda db: CacheService(db).update_translated_desc(
                                        platform,
                                        video_id,
                                        translated_desc,
                                        request.download_mode,
                                        cache_quality,
                                        original_description=original_description,
                                    ),
                                )
                            except Exception as backfill_err:
                                logger.warning(
                                    "CACHE-TRANSLATION-BACKFILL-FAILED {}:{} error={}",
                                    platform,
                                    video_id,
                                    backfill_err,
                                )
                else:
                    translation_result = TranslationResult(
                        TranslationStatus.skipped_not_requested, None
                    )
                return ResolveResponse(
                    success=True,
                    data=_build_response(
                        cached_info,
                        _translation_text(translation_result),
                        translation_result.status,
                        public_origin=_public_origin(http_request),
                    ),
                )

        # Step 4: Resolve video info
        resolver = get_video_resolver()
        resolver_kwargs = {
            "platform": platform,
            "video_id": video_id or "",
            "original_url": original_url,
            "use_hybrid": use_hybrid,
        }
        if request.download_mode == "audio":
            resolver_kwargs["download_mode"] = request.download_mode
        if request.quality is not None:
            resolver_kwargs["quality"] = request.quality
        video_info, provider_name = await resolver.resolve(**resolver_kwargs)
        log_data["provider"] = provider_name

        # hybrid / by_url 兜底路径：用解析出的真实 id 归一化回填（缓存语义 codex #8 / 评审 Issue 5）
        if use_hybrid or not video_id:
            video_id = video_info.video_id
            log_data["video_id"] = video_id

        # Step 5: Translate description (if requested and not Chinese)
        if request.translate:
            translation = get_translation_service()
            translation_result = await translation.translate_to_chinese(
                video_info.description
            )
            translated_desc = _translation_text(translation_result)

        # Step 6: Cache result
        await _run_db(
            db_override,
            lambda db: CacheService(db).cache_video(
                platform,
                video_id,
                video_info,
                translated_desc,
                request.download_mode,
                cache_quality,
            ),
        )

        # Step 7: Return response
        log_data["success"] = True
        return ResolveResponse(
            success=True,
            data=_build_response(
                video_info,
                translated_desc,
                translation_result.status,
                public_origin=_public_origin(http_request),
            ),
        )

    except HTTPException:
        raise
    except AudioNotAvailableError as e:
        logger.info(f"Audio resolution unavailable: {e}")
        log_data["error_msg"] = str(e)
        raise HTTPException(status_code=400, detail=str(e))
    except VideoResolverError as e:
        logger.error(f"Video resolution failed: {e}")
        log_data["error_msg"] = str(e)[:500]
        return ResolveResponse(success=False, error=str(e))
    except Exception as e:
        logger.exception("RESOLVE-UNHANDLED-ERROR")
        log_data["error_msg"] = str(e)[:500]
        return ResolveResponse(success=False, error="Internal error")
    finally:
        # Write usage log (never blocks response)
        duration_ms = int((time.monotonic() - start_time) * 1000)
        try:
            await _run_db(db_override, _insert_usage_log, log_data, duration_ms)
        except Exception as log_err:
            logger.warning(f"Failed to write usage log: {log_err}")


def _public_origin(http_request: Request) -> str:
    """显式 PUBLIC_BASE_URL 优先；未配置则用当前请求的 Host。"""
    configured = (settings.PUBLIC_BASE_URL or "").strip()
    if configured:
        return configured.rstrip("/")
    return str(http_request.base_url).rstrip("/")


def _absolutize_video_url(video_url: str, public_origin: str) -> str:
    """只补全以 / 开头的相对路径；第三方绝对 URL 原样返回。"""
    if not video_url.startswith("/") or not public_origin:
        return video_url
    return f"{public_origin.rstrip('/')}{video_url}"


def _translation_text(result: TranslationResult) -> Optional[str]:
    """Expose translated text only for a successful translation."""
    return result.text if result.status == TranslationStatus.ok else None


def _build_response(
    video_info,
    translated_desc=None,
    translation_status: Optional[TranslationStatus] = None,
    public_origin: str = "",
) -> VideoInfoResponse:
    """Build VideoInfoResponse from VideoInfo object."""
    return VideoInfoResponse(
        platform=video_info.platform,
        video_id=video_info.video_id,
        title=video_info.title,
        description=video_info.description,
        translated_description=translated_desc,
        translation_status=translation_status,
        author_name=video_info.author_name,
        author_id=video_info.author_id,
        video_url=_absolutize_video_url(video_info.video_url, public_origin),
        media_type=video_info.media_type,
        width=video_info.width,
        height=video_info.height,
        duration=video_info.duration,
        quality=video_info.quality,
        variants=(
            [
                VideoVariant(
                    url=_absolutize_video_url(variant["url"], public_origin),
                    bitrate=variant.get("bitrate"),
                    width=variant.get("width", 0),
                    height=variant.get("height", 0),
                    quality=variant.get("quality"),
                )
                for variant in video_info.variants
            ]
            if video_info.variants is not None
            else None
        ),
        view_count=video_info.view_count,
        like_count=video_info.like_count,
        comment_count=video_info.comment_count,
        share_count=video_info.share_count,
        collect_count=video_info.collect_count,
        create_time=video_info.create_time.isoformat()
        if video_info.create_time
        else None,
        publish_time=video_info.publish_time,
        provider=video_info.provider,
    )


@router.get("/platforms")
async def list_platforms():
    """List all supported platforms and their providers."""
    resolver = get_video_resolver()
    platforms = {}
    for platform in resolver.get_supported_platforms():
        platforms[platform] = resolver.get_providers_for_platform(platform)
    return {"platforms": platforms}
