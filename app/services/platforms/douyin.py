"""
抖音平台解析服务
"""

from typing import Optional, Dict, Any
from loguru import logger

from ...utils.text_normalize import derive_short_title, normalize_native_title
from .base import BasePlatformService, VideoInfo


class DouyinService(BasePlatformService):
    """
    抖音平台服务类
    """

    def __init__(self, api_key: str, api_base: str):
        super().__init__(api_key, api_base)
        self.endpoint = f"{api_base}/api/v1/douyin/web/fetch_one_video"

    def _extract_detail(self, response_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        从 TikHub 响应中定位「作品详情」对象（schema 自适应）。

        实测三种响应结构：
        - web v1/v2 与 app v3：详情在 ``data.aweme_detail``
        - hybrid/video_data：详情字段直接铺在 ``data`` 上（无 aweme_detail 包裹）

        Returns:
            Optional[Dict]: 作品详情字典；无法定位时返回 None
        """
        data = self._safe_get(response_data, "data")
        if not isinstance(data, dict):
            return None
        aweme_detail = data.get("aweme_detail")
        if isinstance(aweme_detail, dict) and aweme_detail:
            return aweme_detail
        # hybrid：data 本身即详情
        if "aweme_id" in data:
            return data
        return None

    def _is_h265(self, item: Any) -> bool:
        """判断 bit_rate 档位是否为 H.265 / ByteVC1 编码。"""
        if not isinstance(item, dict):
            return False
        return (
            self._parse_count(item.get("is_h265")) == 1
            or self._parse_count(item.get("is_bytevc1")) == 1
        )

    def _parse_response(
        self, response_data: Dict[str, Any], quality: Optional[str] = None
    ) -> Optional[VideoInfo]:
        """
        解析抖音API响应数据（schema 自适应，通吃 web/app/hybrid 三种结构）

        Args:
            response_data: API响应数据

        Returns:
            Optional[VideoInfo]: 解析后的视频信息对象
        """
        try:
            aweme_detail = self._extract_detail(response_data)
            if not aweme_detail:
                logger.error("抖音响应数据中缺少作品详情字段(aweme_detail / data)")
                return None

            # 基础信息
            video_id = self._safe_get(aweme_detail, "aweme_id", "")
            native_title = self._safe_get(aweme_detail, "item_title", "")
            description = self._safe_get(aweme_detail, "desc", "")
            title = normalize_native_title(str(native_title)) or derive_short_title(
                str(description)
            )

            duration = None
            for raw_ms in (
                self._safe_get(aweme_detail, "duration"),
                self._safe_get(aweme_detail, "video.duration"),
            ):
                duration_ms = raw_ms if isinstance(raw_ms, float) else self._parse_count(raw_ms)
                if duration_ms is not None and duration_ms > 0:
                    duration = int(duration_ms) // 1000
                    break

            # 作者信息
            author = self._safe_get(aweme_detail, "author", {})
            author_name = self._safe_get(author, "nickname", "")
            author_id = self._safe_get(author, "unique_id", "")

            # 视频文件信息
            play_addr_h264 = self._safe_get(aweme_detail, "video.play_addr_h264")
            h264_url = (
                self._safe_get(play_addr_h264, "url_list.0", "")
                if isinstance(play_addr_h264, dict)
                else ""
            )
            raw_bit_rate = self._safe_get(aweme_detail, "video.bit_rate", [])
            bit_rate_list = raw_bit_rate if isinstance(raw_bit_rate, list) else []
            if not h264_url and not bit_rate_list:
                logger.error("抖音响应数据中缺少视频下载信息")
                return None

            selected_bit_rate = None
            if quality is not None and bit_rate_list:
                cap = int(quality[:-1])
                candidates = []
                for item in bit_rate_list:
                    play_addr = item.get("play_addr") if isinstance(item, dict) else None
                    if not isinstance(play_addr, dict) or not self._safe_get(
                        play_addr, "url_list.0", ""
                    ):
                        continue
                    w = self._parse_count(play_addr.get("width")) or 0
                    h = self._parse_count(play_addr.get("height")) or 0
                    if w > 0 and h > 0:
                        candidates.append((item, min(w, h)))

                if candidates:
                    # 优先在非 H.265 候选中按上限选流，无 H.264 候选时再放宽到 H.265。
                    h264_candidates = [
                        c for c in candidates if not self._is_h265(c[0])
                    ]
                    pool = h264_candidates or candidates
                    at_or_below = [item for item in pool if item[1] <= cap]
                    if at_or_below:
                        selected_bit_rate = max(
                            at_or_below,
                            key=lambda item: (
                                item[1],
                                self._parse_count(item[0].get("bit_rate")) or 0,
                            ),
                        )[0]
                    else:
                        selected_bit_rate = min(
                            [item for item in pool if item[1] > cap],
                            key=lambda item: (
                                item[1],
                                -(self._parse_count(item[0].get("bit_rate")) or 0),
                            ),
                        )[0]

            if selected_bit_rate is None and h264_url:
                video_url = h264_url
                width = self._safe_get(play_addr_h264, "width", 0)
                height = self._safe_get(play_addr_h264, "height", 0)
                quality_label = "h264_original"
            else:
                bit_rate = selected_bit_rate
                if bit_rate is None:
                    # 无 play_addr_h264 时优先取非 H.265 档位，全为 H.265 则回落第一档。
                    bit_rate = next(
                        (
                            item
                            for item in bit_rate_list
                            if isinstance(item, dict)
                            and not self._is_h265(item)
                            and self._safe_get(item, "play_addr.url_list.0", "")
                        ),
                        bit_rate_list[0],
                    )
                video_url = self._safe_get(bit_rate, "play_addr.url_list.0", "")
                width = self._safe_get(bit_rate, "play_addr.width", 0)
                height = self._safe_get(bit_rate, "play_addr.height", 0)
                quality_label = self._safe_get(bit_rate, "gear_name", "")

            # 统计信息
            statistics = self._safe_get(aweme_detail, "statistics", {})
            view_count = self._parse_count(self._safe_get(statistics, "play_count"))
            like_count = self._parse_count(self._safe_get(statistics, "digg_count"))
            comment_count = self._parse_count(self._safe_get(statistics, "comment_count"))
            share_count = self._parse_count(self._safe_get(statistics, "share_count"))
            collect_count = self._parse_count(self._safe_get(statistics, "collect_count"))

            # 时间信息
            create_time = self._parse_timestamp(self._safe_get(aweme_detail, "create_time"))

            return VideoInfo(
                video_id=video_id,
                platform="douyin",
                title=title,
                description=description,
                author_name=author_name,
                author_id=author_id,
                video_url=video_url,
                width=width,
                height=height,
                duration=duration,
                quality=quality_label,
                view_count=view_count,
                like_count=like_count,
                comment_count=comment_count,
                share_count=share_count,
                collect_count=collect_count,
                create_time=create_time,
                raw_data=response_data
            )

        except Exception as e:
            logger.error(f"解析抖音响应数据失败: {e}")
            return None
