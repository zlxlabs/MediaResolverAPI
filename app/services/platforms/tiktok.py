"""
TikTok platform resolver service.
"""

import json
from pathlib import Path
from datetime import datetime
from typing import Optional, Dict, Any
from loguru import logger

from ...utils.text_normalize import derive_short_title
from .base import BasePlatformService, VideoInfo


class TikTokService(BasePlatformService):
    """
    TikTok platform service (response parser; fetching handled by TikHubProvider).
    """

    def _save_error_response(self, response_data: Dict[str, Any], error_type: str) -> str:
        """
        Save error response to JSON file.

        校验路径（TikHubProvider._tiktok_has_playable）会对降级链上每个端点调用
        _parse_response；解析失败时若每次都落盘，5 端点链会放大写盘（评审 Issue 12）。
        故当 suppress_error_save=True 时跳过落盘——校验只关心能否解析出直链，不需调试件。

        Args:
            response_data: Response data
            error_type: Error type description

        Returns:
            str: Saved file path（被抑制时返回 ""）
        """
        if getattr(self, "suppress_error_save", False):
            return ""
        try:
            # Create error log directory
            error_dir = Path("./logs/error_responses")
            error_dir.mkdir(parents=True, exist_ok=True)

            # Generate filename with timestamp
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"tiktok_error_{error_type}_{timestamp}.json"
            filepath = error_dir / filename

            # Save response data
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(response_data, f, ensure_ascii=False, indent=2)

            logger.info(f"Error response saved to: {filepath}")
            return str(filepath)

        except Exception as e:
            logger.error(f"Failed to save error response: {e}")
            return ""

    def _parse_response(
        self, response_data: Dict[str, Any], quality: Optional[str] = None
    ) -> Optional[VideoInfo]:
        """
        Parse TikTok API response data.

        Supports two response formats:
        1. Old format: data.aweme_detail.*
        2. New format: data.*

        Video source selection priority:
        1. play_addr_h264 (H264 codec, usually higher quality)
        2. Highest bit_rate entry from the bit_rate array

        Args:
            response_data: API response data

        Returns:
            Optional[VideoInfo]: Parsed video info object
        """
        try:
            # Get data source: try old format first, then new format
            aweme_detail = self._safe_get(response_data, "data.aweme_detail")
            if aweme_detail:
                logger.info("Using old TikTok API response format (data.aweme_detail)")
                data_source = aweme_detail
            else:
                data_source = self._safe_get(response_data, "data")
                if not data_source:
                    logger.error("TikTok response missing both 'data.aweme_detail' and 'data' fields")

                    filepath = self._save_error_response(response_data, "missing_data")
                    logger.error(f"Full response saved to: {filepath}")
                    return None

                logger.info("Using new TikTok API response format (data)")

            # Basic info
            video_id = self._safe_get(data_source, "aweme_id", "")
            description = self._safe_get(data_source, "desc", "")

            # Author info
            author = self._safe_get(data_source, "author", {})
            author_name = self._safe_get(author, "nickname", "")
            author_id = self._safe_get(author, "unique_id", "")

            # Video file info
            # Priority 1: Use play_addr_h264 (H264 codec, usually higher quality)
            play_addr_h264 = self._safe_get(data_source, "video.play_addr_h264")
            bit_rate_list = self._safe_get(data_source, "video.bit_rate", [])
            selected_bit_rate = None
            if quality is not None and isinstance(bit_rate_list, list):
                cap = int(quality[:-1])
                candidates = []
                for item in bit_rate_list:
                    play_addr = item.get("play_addr") if isinstance(item, dict) else None
                    if not isinstance(play_addr, dict) or not play_addr.get("url_list"):
                        continue
                    width = self._parse_count(play_addr.get("width")) or 0
                    height = self._parse_count(play_addr.get("height")) or 0
                    if width > 0 and height > 0:
                        candidates.append((item, min(width, height)))
                if candidates:
                    at_or_below = [item for item in candidates if item[1] <= cap]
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
                            [item for item in candidates if item[1] > cap],
                            key=lambda item: (
                                item[1],
                                -(self._parse_count(item[0].get("bit_rate")) or 0),
                            ),
                        )[0]

            if quality is not None and selected_bit_rate is None:
                logger.warning(
                    "TikTok quality cap ignored: bit_rate list has no usable "
                    "resolution metadata; using default video source"
                )

            if selected_bit_rate:
                video_url = self._safe_get(selected_bit_rate, "play_addr.url_list.0", "")
                width = self._safe_get(selected_bit_rate, "play_addr.width", 0)
                height = self._safe_get(selected_bit_rate, "play_addr.height", 0)
                quality_label = self._safe_get(selected_bit_rate, "gear_name", "")
                selected_bitrate = selected_bit_rate.get("bit_rate", 0)
                logger.info(
                    f"Using capped bit_rate: {quality_label}, {width}x{height}, "
                    f"bitrate={selected_bitrate}"
                )
            elif play_addr_h264:
                video_url = self._safe_get(play_addr_h264, "url_list.0", "")
                width = self._safe_get(play_addr_h264, "width", 0)
                height = self._safe_get(play_addr_h264, "height", 0)
                quality_label = "h264_original"
                logger.info(f"Using play_addr_h264: {width}x{height}")
            else:
                # Priority 2: Select highest bit_rate from bit_rate array
                if not bit_rate_list:
                    logger.error("TikTok response missing video download info")

                    filepath = self._save_error_response(response_data, "missing_video_info")
                    logger.error(f"Full response saved to: {filepath}")
                    return None

                # Find the highest bit_rate entry
                best_bit_rate = max(bit_rate_list, key=lambda x: x.get("bit_rate", 0))
                video_url = self._safe_get(best_bit_rate, "play_addr.url_list.0", "")
                width = self._safe_get(best_bit_rate, "play_addr.width", 0)
                height = self._safe_get(best_bit_rate, "play_addr.height", 0)
                quality_label = self._safe_get(best_bit_rate, "gear_name", "")
                selected_bitrate = best_bit_rate.get("bit_rate", 0)
                logger.info(f"Using best bit_rate: {quality_label}, {width}x{height}, bitrate={selected_bitrate}")

            # Statistics
            statistics = self._safe_get(data_source, "statistics", {})
            view_count = self._parse_count(self._safe_get(statistics, "play_count"))
            like_count = self._parse_count(self._safe_get(statistics, "digg_count"))
            comment_count = self._parse_count(self._safe_get(statistics, "comment_count"))
            share_count = self._parse_count(self._safe_get(statistics, "share_count"))
            collect_count = self._parse_count(self._safe_get(statistics, "collect_count"))

            # Time info
            create_time = self._parse_timestamp(self._safe_get(data_source, "create_time"))

            return VideoInfo(
                video_id=video_id,
                platform="tiktok",
                title=derive_short_title(str(description)),
                description=description,
                author_name=author_name,
                author_id=author_id,
                video_url=video_url,
                width=width,
                height=height,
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
            logger.error(f"Failed to parse TikTok response: {e}")

            filepath = self._save_error_response(response_data, "parse_exception")
            logger.error(f"Full response saved to: {filepath}")
            return None
