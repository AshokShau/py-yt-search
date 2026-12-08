import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import unquote, urlencode

import aiohttp

from py_yt.core.constants import (
    ResultMode,
    channelElementKey,
    playlistElementKey,
    richItemKey,
    shelfElementKey,
    userAgent,
    videoElementKey,
)
from py_yt.core.requests import RequestCore
from py_yt.core.session import get_session
from py_yt.core.suggestions import SuggestionsCore
from py_yt.handlers.componenthandler import ComponentHandler
from py_yt.handlers.requesthandler import RequestHandler

logger = logging.getLogger(__name__)


class SearchCore(RequestCore, RequestHandler, ComponentHandler):
    response: Optional[Union[str, List[Any], Dict[str, Any]]] = None
    responseSource: Optional[Any] = None
    resultComponents: List[Dict[str, Any]] = []
    searchMode: Tuple[bool, bool, bool] = (True, True, True)

    def __init__(
        self,
        query: str,
        limit: int,
        language: str,
        region: str,
        searchPreferences: str,
        timeout: float,
        with_live: bool = True,
        max_retries: int = 2,
        proxy: Optional[str] = None,
    ) -> None:
        super().__init__(
            timeout=timeout,
            max_retries=max_retries,
            proxy=proxy,
        )
        self.query: str = query
        self.limit: int = limit
        self.language: str = language
        self.region: str = region
        self.searchPreferences: str = searchPreferences
        self.timeout: float = timeout
        self.with_live: bool = with_live
        self.continuationKey: Optional[str] = None

    def _extract_video_id(self, query: str) -> Optional[str]:
        video_patterns = [
            r"(?:https?:\/\/)?(?:www\.)?youtube\.com\/watch\?v=([a-zA-Z0-9_-]{11})",
            r"(?:https?:\/\/)?(?:www\.)?youtu\.be\/([a-zA-Z0-9_-]{11})",
            r"(?:https?:\/\/)?(?:www\.)?youtube\.com\/embed\/([a-zA-Z0-9_-]{11})",
            r"(?:https?:\/\/)?(?:www\.)?youtube\.com\/v\/([a-zA-Z0-9_-]{11})",
            r"(?:https?:\/\/)?(?:www\.)?youtube\.com\/shorts\/([a-zA-Z0-9_-]{11})",
            r"(?:https?:\/\/)?(?:www\.)?youtube\.com\/live\/([a-zA-Z0-9_-]{11})",
            r"^([a-zA-Z0-9_-]{11})$",
        ]
        for pattern in video_patterns:
            if match := re.search(pattern, query.strip()):
                return match.group(1)
        return None

    def _get_request_body(self) -> None:
        q = self.query
        target_video_id = self._extract_video_id(self.query)
        is_video_id_or_url = target_video_id is not None
        if is_video_id_or_url and target_video_id:
            q = target_video_id

        params = (
            unquote(self.searchPreferences)
            if self.searchPreferences and not is_video_id_or_url
            else None
        )

        self.url = self._build_url("search")
        self.data = self._build_payload(
            language=self.language,
            region=self.region,
            query=q,
            params=params,
            continuation=self.continuationKey,
        )

    async def _make_request(self) -> None:
        self._get_request_body()
        request = await self.post_request()
        if request:
            self.response = await request.text()
        else:
            raise Exception("ERROR: Could not make request.")

    def result(self, mode: int = ResultMode.dict) -> Union[str, Dict[str, Any]]:
        """Returns the search result in dict or JSON format."""
        if mode == ResultMode.json:
            return json.dumps({"result": self.resultComponents}, indent=4)
        return {"result": self.resultComponents}

    async def _get_oembed_title(self, video_id: str) -> Optional[str]:
        url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
        try:
            session = await get_session()
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            async with session.get(url, proxy=self.proxy_url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, dict) and data.get("title"):
                        return str(data["title"])
        except Exception as e:
            logger.debug(f"oEmbed title fetch failed for video ID {video_id}: {e}")
        return None

    async def next(self) -> Dict[str, Any]:
        is_continuation = self.continuationKey is not None
        self.response = None
        self.responseSource = None
        self.resultComponents = []

        target_video_id = self._extract_video_id(self.query)

        primary_error: Optional[Exception] = None
        try:
            await self._make_request()
            self._parse_source()
            self._get_components(*self.searchMode)
        except Exception as exc:
            primary_error = exc
            logger.debug("Primary search failed for %r: %s", self.query, exc)

        if primary_error is not None and is_continuation:
            raise primary_error

        if not self.resultComponents and not target_video_id and not is_continuation:
            self.continuationKey = None
            await self._fallback_search()
            if not self.resultComponents and primary_error is not None:
                raise primary_error

        if target_video_id and self.searchMode[0]:
            match = next(
                (item for item in self.resultComponents if item.get("id") == target_video_id),
                None,
            )
            if match is None:
                match = await self._search_video_url(target_video_id)
            self.resultComponents = [match] if match is not None else []
            if match is None and primary_error is not None:
                raise primary_error

        return {
            "result": self.resultComponents,
        }

    async def _search_video_url(self, video_id: str) -> Optional[Dict[str, Any]]:
        original_query, original_limit = self.query, self.limit
        original_preferences = self.searchPreferences
        self.query = f"https://youtu.be/{video_id}"
        self.limit = max(self.limit, 20)
        self.searchPreferences = ""
        self.continuationKey = None
        try:
            try:
                await self._search_results_page()
            except Exception as exc:
                logger.debug("URL search page failed for %s: %s", video_id, exc)
            match = next(
                (item for item in self.resultComponents if item.get("id") == video_id),
                None,
            )
            if match is not None:
                return match

            title = await self._get_oembed_title(video_id)
            if not title:
                return None
            self.query = title
            self.response = None
            self.responseSource = None
            self.resultComponents = []
            self.continuationKey = None
            try:
                await self._search_results_page()
            except Exception as exc:
                logger.debug("URL title page failed for %s: %s", video_id, exc)
            match = next(
                (item for item in self.resultComponents if item.get("id") == video_id),
                None,
            )
            if match is not None:
                return match

            self.resultComponents = []
            self.continuationKey = None
            try:
                await self._make_request()
                self._parse_source()
                self._get_components(*self.searchMode)
            except Exception as exc:
                logger.debug("URL title API search failed for %s: %s", video_id, exc)
            return next(
                (item for item in self.resultComponents if item.get("id") == video_id),
                None,
            )
        finally:
            self.query = original_query
            self.limit = original_limit
            self.searchPreferences = original_preferences
            self.continuationKey = None

    async def _search_results_page(self) -> bool:
        """Use YouTube's search page and its current WEB configuration as a fallback."""
        page_preferences = unquote(self.searchPreferences) if self.searchPreferences else None
        if self.searchMode == (True, False, False):
            # YouTube can return an empty video-filtered page for queries that
            # have playable videos on the unfiltered page.
            page_preferences = None
        query_params = {"search_query": self.query}
        if page_preferences:
            query_params["sp"] = page_preferences
        page_url = f"https://www.youtube.com/results?{urlencode(query_params)}"
        session = await get_session()
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        headers = {
            "User-Agent": userAgent,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": f"{self.language},en;q=0.9",
        }
        async with session.get(
            page_url, headers=headers, proxy=self.proxy_url, timeout=timeout
        ) as response:
            response.raise_for_status()
            chunks = []
            page_size = 0
            async for chunk in response.content.iter_chunked(64 * 1024):
                page_size += len(chunk)
                if page_size > 5 * 1024 * 1024:
                    raise ValueError("YouTube search page exceeded 5 MiB")
                chunks.append(chunk)
        page_bytes = b"".join(chunks)
        page = page_bytes.decode("utf-8", errors="replace")

        decoder = json.JSONDecoder()
        for marker in (
            r"var\s+ytInitialData\s*=\s*",
            r"window\[\s*['\"]ytInitialData['\"]\s*\]\s*=\s*",
        ):
            match = re.search(marker, page)
            if match:
                try:
                    data, _ = decoder.raw_decode(page[match.end():].lstrip())
                except json.JSONDecodeError:
                    continue
                self.response = data
                self.responseSource = None
                self._parse_source()
                self._get_components(*self.searchMode)
                if self.resultComponents:
                    return True

        self.continuationKey = None

        config = {}
        for key in ("INNERTUBE_API_KEY", "INNERTUBE_CLIENT_VERSION", "VISITOR_DATA"):
            match = re.search(r'"' + key + r'"\s*:\s*"([^"\\]+)"', page)
            if match:
                config[key] = match.group(1)
        if not config.get("INNERTUBE_API_KEY") or not config.get(
            "INNERTUBE_CLIENT_VERSION"
        ):
            return False

        payload = self._build_payload(
            language=self.language,
            region=self.region,
            client_version=config["INNERTUBE_CLIENT_VERSION"],
            query=self.query,
            params=page_preferences,
        )
        client = payload["context"]["client"]
        client["originalUrl"] = page_url
        client["platform"] = "DESKTOP"
        if config.get("VISITOR_DATA"):
            client["visitorData"] = config["VISITOR_DATA"]
        api_headers = {
            **headers,
            "Content-Type": "application/json",
            "Origin": "https://www.youtube.com",
            "Referer": page_url,
            "X-YouTube-Client-Name": "1",
            "X-YouTube-Client-Version": config["INNERTUBE_CLIENT_VERSION"],
        }
        if config.get("VISITOR_DATA"):
            api_headers["X-Goog-Visitor-Id"] = config["VISITOR_DATA"]
        api_url = self._build_url("search", {"key": config["INNERTUBE_API_KEY"]})
        async with session.post(
            api_url,
            headers=api_headers,
            json=payload,
            proxy=self.proxy_url,
            timeout=timeout,
        ) as response:
            response.raise_for_status()
            self.response = await response.json()
        self.responseSource = None
        self._parse_source()
        self._get_components(*self.searchMode)
        return bool(self.resultComponents)

    async def _fallback_search(self) -> None:
        """Attempts to recover search results when YouTube blocks or returns empty results for a query."""
        try:
            if await self._search_results_page():
                logger.debug("Search page fallback succeeded for %r", self.query)
                return
        except Exception as e:
            logger.debug("Search page fallback failed for %r: %s", self.query, e)

        try:
            self._get_request_body()
            request = await self.post_request(client_profiles=["WEB_REMIX"], exc_info=False)
            if request:
                self.response = await request.text()
                self._parse_source()
                self._get_components(*self.searchMode)
                if self.resultComponents:
                    logger.debug(f"Search fallback succeeded using WEB_REMIX for query: {self.query!r}")
                    return
        except Exception as e:
            logger.debug(f"WEB_REMIX fallback attempt failed for query {self.query!r}: {e}")

        candidates: List[str] = []
        try:
            sug_core = SuggestionsCore(
                language=self.language,
                region=self.region,
                timeout=self.timeout,
                proxy=self.proxy_url,
            )
            sug_resp = await sug_core._get(self.query)
            if isinstance(sug_resp, dict) and "result" in sug_resp:
                for s in sug_resp["result"]:
                    if isinstance(s, str):
                        clean_s = s.strip()
                        if (
                            clean_s
                            and clean_s.lower() != self.query.strip().lower()
                            and clean_s not in candidates
                        ):
                            candidates.append(clean_s)
        except Exception as e:
            logger.debug(f"Search suggestions fetch failed during fallback: {e}")

        base_q = self.query.strip()
        for suffix in ["song", "video", "lyrics"]:
            suffixed = f"{base_q} {suffix}"
            if suffixed not in candidates:
                candidates.append(suffixed)

        orig_query = self.query
        for cand in candidates[:6]:
            self.query = cand
            self.continuationKey = None
            self.response = None
            self.responseSource = None
            self.resultComponents = []

            try:
                await self._make_request()
                self._parse_source()
                self._get_components(*self.searchMode)
                if self.resultComponents:
                    logger.debug(f"Search fallback succeeded with query: {cand!r}")
                    break
            except Exception as e:
                logger.debug(f"Fallback attempt failed for candidate {cand!r}: {e}")

        if not self.resultComponents:
            self.query = orig_query

    def _get_components(
        self, find_videos: bool, find_channels: bool, find_playlists: bool
    ) -> None:
        self.resultComponents = []
        if not self.responseSource or not isinstance(self.responseSource, list):
            return

        for element in self.responseSource:
            if not isinstance(element, dict):
                continue
            if videoElementKey in element and find_videos:
                videoComponent = self._get_video_component(element)
                if not self.with_live and videoComponent["duration"] is None:
                    continue
                self.resultComponents.append(videoComponent)
            if channelElementKey in element and find_channels:
                self.resultComponents.append(self._get_channel_component(element))
            if (
                playlistElementKey in element or "lockupViewModel" in element
            ) and find_playlists:
                self.resultComponents.append(self._get_playlist_component(element))
            if shelfElementKey in element and find_videos:
                shelfComp = self._get_shelf_component(element)
                shelfElements = (
                    shelfComp.get("elements") if isinstance(shelfComp, dict) else None
                )
                if shelfElements and isinstance(shelfElements, list):
                    for shelfElement in shelfElements:
                        if isinstance(shelfElement, dict):
                            videoComponent = self._get_video_component(
                                shelfElement,
                                shelf_title=shelfComp.get("title"),
                            )
                            if not self.with_live and videoComponent["duration"] is None:
                                continue
                            self.resultComponents.append(videoComponent)
            if richItemKey in element and find_videos:
                richItemElement = self._get_value(element, [richItemKey, "content"])
                if (
                    isinstance(richItemElement, dict)
                    and videoElementKey in richItemElement
                ):
                    videoComponent = self._get_video_component(richItemElement)
                    if not self.with_live and videoComponent["duration"] is None:
                        continue
                    self.resultComponents.append(videoComponent)
            if (
                any(
                    k in element
                    for k in (
                        "musicResponsiveListItemRenderer",
                        "listItemViewModel",
                        "musicListItemWrapperModel",
                    )
                )
                and find_videos
            ):
                musicComponent = self._get_music_video_component(element)
                if musicComponent and (
                    self.with_live or musicComponent["duration"] is not None
                ):
                    self.resultComponents.append(musicComponent)
            if len(self.resultComponents) >= self.limit:
                break
