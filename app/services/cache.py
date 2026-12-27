"""
缓存服务模块
管理视频信息的数据库缓存
"""

from typing import Optional
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session
from loguru import logger

from ..models.video_cache import VideoCache
from .platforms.base import VideoInfo
from ..core.config import settings


_SHORT_LIVED_COBALT_STATUSES = ("tunnel", "local-processing")


def _cobalt_status(raw_data: object) -> Optional[str]:
    status = raw_data.get("status") if isinstance(raw_data, dict) else None
    return status if isinstance(status, str) else None


def _normalize_quality(quality: Optional[str]) -> str:
    """将缺省质量统一为缓存键中的空串。"""
    return quality or ""


class CacheService:
    """
    缓存服务类
    提供视频信息的缓存功能
    """

    def __init__(self, db: Session):
        """
        初始化缓存服务

        Args:
            db: 数据库会话
        """
        self.db = db

    def get_cached_video(
        self,
        platform: str,
        video_id: str,
        download_mode: str = "video",
        quality: Optional[str] = None,
    ) -> tuple[Optional[VideoInfo], Optional[str]]:
        """
        获取缓存的视频信息和翻译结果

        Args:
            platform: 平台名称
            video_id: 视频ID

        Returns:
            tuple[Optional[VideoInfo], Optional[str]]: 缓存的视频信息和翻译后的描述，如果不存在或已过期返回None
        """
        if not settings.CACHE_ENABLED:
            return None, None

        quality = _normalize_quality(quality)
        try:
            cache_record = self.db.query(VideoCache).filter(
                VideoCache.platform == platform,
                VideoCache.video_id == video_id,
                VideoCache.download_mode == download_mode,
                VideoCache.quality == quality,
            ).first()

            if not cache_record:
                logger.debug(f"缓存中未找到视频: {platform}:{video_id}")
                return None, None

            if cache_record.is_expired:
                deleted = self.db.query(VideoCache).filter(
                    VideoCache.id == cache_record.id,
                    VideoCache.expires_at < datetime.now(timezone.utc),
                ).delete(synchronize_session=False)
                self.db.commit()
                if deleted:
                    logger.info(f"缓存已过期，删除记录: {platform}:{video_id}")
                return None, None

            cached_data = cache_record.video_data
            provider = cached_data.get("provider", cache_record.provider)
            raw_data = cached_data.get("raw_data")
            if provider == "cobalt":
                status = _cobalt_status(raw_data)
                short_lived = status in _SHORT_LIVED_COBALT_STATUSES
                if raw_data is None and (video_url := cached_data.get("video_url")):
                    url = urlsplit(video_url)
                    short_lived = url.path.endswith("/tunnel") and bool(url.query)
                if short_lived:
                    # 只删仍与读取时一致的短链，不误删并发写入的正常直链。
                    deleted = self.db.query(VideoCache).filter(
                        VideoCache.id == cache_record.id,
                        VideoCache.provider == cache_record.provider,
                        VideoCache.video_data["provider"].as_string() == cached_data.get("provider"),
                        VideoCache.video_data["raw_data"]["status"].as_string() == status,
                        VideoCache.video_data["video_url"].as_string() == cached_data.get("video_url"),
                    ).delete(synchronize_session=False)
                    self.db.commit()
                    if deleted:
                        logger.info("删除旧的短命 Cobalt 缓存: {}:{}", platform, video_id)
                    return None, None

            # 从缓存数据构建VideoInfo对象
            video_info = VideoInfo(
                video_id=cached_data.get("video_id", ""),
                platform=cached_data.get("platform", ""),
                title=cached_data.get("title", ""),
                description=cached_data.get("description", ""),
                author_name=cached_data.get("author_name", ""),
                author_id=cached_data.get("author_id", ""),
                video_url=cached_data.get("video_url", ""),
                width=cached_data.get("width", 0),
                height=cached_data.get("height", 0),
                duration=cached_data.get("duration"),
                quality=cached_data.get("quality"),
                media_type=cached_data.get("media_type", "video"),
                variants=cached_data.get("variants"),
                view_count=cached_data.get("view_count"),
                like_count=cached_data.get("like_count"),
                comment_count=cached_data.get("comment_count"),
                share_count=cached_data.get("share_count"),
                collect_count=cached_data.get("collect_count"),
                create_time=datetime.fromisoformat(cached_data["create_time"]) if cached_data.get("create_time") else None,
                publish_time=cached_data.get("publish_time"),
                provider=provider,
                raw_data=raw_data
            )

            logger.info(f"从缓存获取视频信息: {platform}:{video_id}")
            return video_info, cache_record.translated_desc

        except Exception as e:
            logger.error(f"获取缓存失败: {e}")
            return None, None

    def cache_video(
        self,
        platform: str,
        video_id: str,
        video_info: VideoInfo,
        translated_desc: Optional[str] = None,
        download_mode: str = "video",
        quality: Optional[str] = None,
    ) -> bool:
        """
        缓存视频信息和翻译结果

        Args:
            platform: 平台名称
            video_id: 视频ID
            video_info: 视频信息对象
            translated_desc: 翻译后的描述（可选）

        Returns:
            bool: 是否缓存成功
        """
        if not settings.CACHE_ENABLED:
            return False

        quality = _normalize_quality(quality)
        try:
            cache_key = self.db.query(VideoCache).filter(
                VideoCache.platform == platform,
                VideoCache.video_id == video_id,
                VideoCache.download_mode == download_mode,
                VideoCache.quality == quality,
            )
            if (
                video_info.provider == "cobalt"
                and _cobalt_status(video_info.raw_data) in _SHORT_LIVED_COBALT_STATUSES
            ):
                # 只清理旧短链或已过期记录，避免误删并发请求刚写入的有效直链。
                # 删除失败沿用 cache_video 的 best-effort 约定（resolve.py 未对缓存写单独兜底）。
                try:
                    deleted = cache_key.filter(
                        VideoCache.provider == "cobalt",
                        or_(
                            VideoCache.expires_at < datetime.now(timezone.utc),
                            VideoCache.video_data["raw_data"]["status"].as_string().in_(
                                _SHORT_LIVED_COBALT_STATUSES
                            ),
                            and_(
                                VideoCache.video_data["raw_data"]["status"].as_string().is_(None),
                                VideoCache.video_data["video_url"].as_string().like("%/tunnel?%"),
                            ),
                        ),
                    ).delete(synchronize_session=False)
                    self.db.commit()
                except Exception as e:
                    self.db.rollback()
                    logger.warning(
                        "COBALT-SHORT-LIVED-EVICT-FAILED platform={} video_id={} error={}",
                        platform, video_id, e,
                    )
                    return False
                logger.debug(
                    "跳过短命 Cobalt 缓存并清理旧短链/过期记录: {}:{} deleted={}",
                    platform, video_id, deleted,
                )
                return False

            existing_cache = cache_key.first()
            # 准备缓存数据
            cache_data = video_info.to_dict()

            if existing_cache:
                # 更新现有缓存
                existing_cache.video_data = cache_data
                existing_cache.translated_desc = translated_desc
                existing_cache.provider = video_info.provider or "tikhub"
                existing_cache.cached_at = datetime.now(timezone.utc)
                existing_cache.expires_at = datetime.now(timezone.utc) + \
                    timedelta(hours=settings.CACHE_TTL_HOURS)
                logger.info(f"更新缓存: {platform}:{video_id}")
            else:
                # 创建新缓存记录
                new_cache = VideoCache(
                    platform=platform,
                    video_id=video_id,
                    download_mode=download_mode,
                    quality=quality,
                    video_data=cache_data,
                    translated_desc=translated_desc,
                    provider=video_info.provider or "tikhub"
                )
                self.db.add(new_cache)
                logger.info(f"创建新缓存: {platform}:{video_id}")

            self.db.commit()
            return True

        except Exception as e:
            logger.error(f"缓存视频信息失败: {e}")
            self.db.rollback()
            return False

    def update_translated_desc(
        self,
        platform: str,
        video_id: str,
        translated_desc: str,
        download_mode: str = "video",
        quality: Optional[str] = None,
        *,
        original_description: str,
    ) -> None:
        """仅在缓存仍保存送译原文时回填译文，不修改 TTL。"""
        quality = _normalize_quality(quality)
        updated = self.db.query(VideoCache).filter(
            VideoCache.platform == platform,
            VideoCache.video_id == video_id,
            VideoCache.download_mode == download_mode,
            VideoCache.quality == quality,
            VideoCache.video_data["description"].as_string() == original_description,
        ).update({VideoCache.translated_desc: translated_desc}, synchronize_session=False)
        self.db.commit()
        if updated == 0:
            logger.info(f"CACHE-TRANSLATION-STALE-SKIP {platform}:{video_id}")

    def clear_cache(
        self, platform: str, video_id: str, download_mode: Optional[str] = None
    ) -> bool:
        """
        清除视频缓存记录；未指定模式时清除该视频的全部下载意图。

        Args:
            platform: 平台名称
            video_id: 视频ID
            download_mode: 下载意图；指定时只清除该模式，否则清除全部模式

        Returns:
            bool: 是否清除成功
        """
        try:
            query = self.db.query(VideoCache).filter(
                VideoCache.platform == platform,
                VideoCache.video_id == video_id,
            )
            if download_mode is not None:
                query = query.filter(VideoCache.download_mode == download_mode)
            cache_records = query.all()

            if cache_records:
                for cache_record in cache_records:
                    self.db.delete(cache_record)
                self.db.commit()
                logger.info(f"清除缓存: {platform}:{video_id}")
                return True
            else:
                logger.debug(f"缓存记录不存在: {platform}:{video_id}")
                return False

        except Exception as e:
            logger.error("清除缓存失败: {}", e)
            self.db.rollback()
            raise

    def clear_expired_cache(self) -> int:
        """
        清理所有过期的缓存记录

        Returns:
            int: 清理的记录数量
        """
        try:
            current_time = datetime.now(timezone.utc)
            count = self.db.query(VideoCache).filter(
                VideoCache.expires_at < current_time
            ).delete()

            if count > 0:
                self.db.commit()
                logger.info(f"清理了{count}条过期缓存记录")

            return count

        except Exception as e:
            logger.error("清理过期缓存失败: {}", e)
            self.db.rollback()
            raise
