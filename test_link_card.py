"""
Link-card generation tests (Issue #22).

OGPは補助情報源であり、Xの汎用HTMLやプロフィールアイコンに依存せず、
twitter-cliの構造化データからリンクカードを生成できることを保証する。

外部ネットワーク・本番アカウントには一切接しない。
"""

import io
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
from atproto import models
from atproto_client.models.blob_ref import IpldLink
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))

import card_image
import x2b
from x2b import (
    BSKY_MAX_THUMBNAIL_BYTES,
    ThumbnailResult,
    build_card_metadata,
    create_external_embed,
    download_thumbnail,
    generate_card_thumbnail,
    get_ogp,
    is_probable_profile_icon_url,
    is_safe_remote_url,
    log_event,
    prepare_thumbnail,
    redact_url,
    thumbnail_candidates,
    validate_ogp,
)

# ============================================================
# ヘルパー
# ============================================================

def make_jpeg(width=800, height=600, color=(64, 96, 160)):
    image = Image.new("RGB", (width, height), color=color)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def make_large_jpeg(min_bytes=1_200_000):
    image = Image.effect_noise((1600, 1200), 100).convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    content = buffer.getvalue()
    assert len(content) >= min_bytes
    return content


def make_response(
    content=b"",
    *,
    status=200,
    headers=None,
    url="https://img.example/x.jpg",
    history=None,
):
    """実際のrequests.Responseに近いテスト用レスポンス。"""
    response = requests.Response()
    response.status_code = status
    response._content = content
    response._content_consumed = True
    response.headers.update(headers or {})
    response.url = url
    response.history = list(history or [])
    return response


def make_upload_response(content):
    """upload_blobが返す実物モデル（pydantic検証を通るBlobRef）。"""
    return models.ComAtprotoRepoUploadBlob.Response(
        blob=models.ComAtprotoRepoDefs.BlobRef(
            ref=IpldLink(**{"$link": "bafkreitest"}),
            mime_type="image/jpeg",
            size=len(content),
        )
    )


def make_post(
    *,
    post_id="111",
    text="hello world",
    name="Test User",
    screen_name="testuser",
    media=None,
    quoted=None,
):
    post = {
        "id": post_id,
        "text": text,
        "author": {
            "name": name,
            "screenName": screen_name,
            "profileImageUrl": (
                "https://pbs.twimg.com/profile_images/1/icon_400x400.jpg"
            ),
        },
        "media": media or [],
        "createdAtISO": "2026-12-20T10:02:15Z",
    }
    if quoted is not None:
        post["quotedTweet"] = quoted
    return post


# ============================================================
# メタデータ生成
# ============================================================

class TestBuildCardMetadata:

    def test_author_and_body(self):
        metadata = build_card_metadata(make_post())
        assert metadata["title"] == "Test User (@testuser)"
        assert metadata["description"] == "hello world"
        assert metadata["uri"] == "https://x.com/testuser/status/111"

    def test_empty_fields(self):
        metadata = build_card_metadata(
            {"id": "1", "text": "", "author": {}}
        )
        assert metadata["title"] not in x2b.GENERIC_OGP_TITLES
        assert metadata["title"] == "X post"
        assert metadata["description"] == ""

    def test_long_body_truncated(self):
        metadata = build_card_metadata(
            make_post(text="あ" * 500)
        )
        assert len(metadata["description"]) <= x2b.CARD_DESCRIPTION_MAX_GRAPHEMES
        assert metadata["description"].endswith("…")

    def test_japanese_emoji_preserved(self):
        text = "日本語の投稿 🎉 改行\nあり"
        metadata = build_card_metadata(make_post(text=text))
        assert "日本語" in metadata["description"]
        assert "🎉" in metadata["description"]

    def test_quoted_post_is_included(self):
        metadata = build_card_metadata(
            make_post(
                quoted={
                    "text": "quoted body",
                    "author": {"screenName": "other"},
                }
            )
        )
        assert "quoted body" in metadata["description"]
        assert "@other" in metadata["description"]


# ============================================================
# OGP検証
# ============================================================

class TestOgpValidation:

    def test_generic_x_title_rejected(self):
        valid, reason = validate_ogp(
            {"title": "X", "description": "", "image": ""},
            "https://x.com/a/status/1",
        )
        assert valid is False
        assert reason == "generic_title"

    def test_empty_metadata_rejected(self):
        valid, reason = validate_ogp(
            {"title": "Something", "description": "", "image": ""},
            "https://x.com/a/status/1",
        )
        assert valid is False
        assert reason == "empty_metadata"

    def test_login_page_rejected(self):
        valid, reason = validate_ogp(
            {"title": "Log in to X", "description": "d", "image": "i"},
            "https://x.com/a/status/1",
        )
        assert valid is False
        assert reason == "error_page"

    def test_post_id_mismatch_rejected(self):
        valid, reason = validate_ogp(
            {
                "title": "Author on X",
                "description": "d",
                "image": "i",
                "url": "https://x.com/a/status/999",
            },
            "https://x.com/a/status/1",
        )
        assert valid is False
        assert reason == "post_id_mismatch"

    def test_rich_ogp_accepted(self):
        valid, reason = validate_ogp(
            {
                "title": "Author on X",
                "description": "body",
                "image": "https://pbs.twimg.com/media/x.jpg",
                "url": "https://x.com/a/status/1",
            },
            "https://x.com/a/status/1",
        )
        assert valid is True
        assert reason == "ok"


class TestGetOgp:

    def test_generic_shell_is_not_valid(self):
        response = make_response(
            b"<html><head><title>X</title></head></html>",
            headers={"Content-Type": "text/html"},
            url="https://x.com/a/status/1",
        )
        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["valid"] is False
        assert ogp["reason"] == "generic_title"

    def test_rich_metadata_is_valid(self):
        html = b"""
        <html><head>
        <meta property="og:title" content="Author on X">
        <meta property="og:description" content="body">
        <meta property="og:image" content="https://pbs.twimg.com/media/x.jpg">
        <meta property="og:url" content="https://x.com/a/status/1">
        </head></html>
        """
        response = make_response(
            html,
            headers={"Content-Type": "text/html"},
            url="https://x.com/a/status/1",
        )
        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["valid"] is True
        assert ogp["title"] == "Author on X"

    def test_http_error_returns_invalid(self):
        response = make_response(status=403)
        with patch("x2b.requests.get", return_value=response) as mock_get:
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["valid"] is False
        assert mock_get.call_count == 1  # 403はリトライしない


# ============================================================
# サムネイル候補の優先順位
# ============================================================

class TestThumbnailCandidates:

    def test_photo_has_priority(self):
        post = make_post(
            media=[{"type": "photo", "url": "https://img.example/p.jpg"}]
        )
        ogp = {
            "valid": True,
            "image": "https://img.example/ogp.jpg",
        }
        candidates = list(thumbnail_candidates(post, ogp))
        assert candidates[0] == ("x_photo", "https://img.example/p.jpg")

    def test_video_preview_used(self):
        post = make_post(
            media=[
                {
                    "type": "video",
                    "url": "https://video.example/v.mp4",
                    "posterUrl": "https://img.example/poster.jpg",
                }
            ]
        )
        candidates = list(thumbnail_candidates(post, {}))
        assert candidates[0] == (
            "video_preview",
            "https://img.example/poster.jpg",
        )

    def test_profile_icon_ogp_not_used(self):
        post = make_post()
        ogp = {
            "valid": True,
            "image": (
                "https://pbs.twimg.com/profile_images/1/icon_400x400.jpg"
            ),
        }
        assert list(thumbnail_candidates(post, ogp)) == []
        assert is_probable_profile_icon_url(ogp["image"]) is True

    def test_invalid_ogp_image_not_used(self):
        post = make_post()
        ogp = {"valid": False, "image": "https://img.example/logo.jpg"}
        assert list(thumbnail_candidates(post, ogp)) == []


# ============================================================
# メディア取得・検証
# ============================================================

class TestMediaValidation:

    def test_profile_icon_url_rejected_without_request(self):
        with patch("x2b.requests.get") as mock_get:
            content, status = download_thumbnail(
                "https://pbs.twimg.com/profile_images/1/icon_400x400.jpg"
            )
        assert content is None
        assert status == "failed"
        mock_get.assert_not_called()

    def test_profile_icon_allowed_for_card_component(self):
        response = make_response(make_jpeg(400, 400))
        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail(
                "https://pbs.twimg.com/profile_images/1/icon_400x400.jpg",
                allow_profile_icon=True,
            )
        assert content is not None
        assert status == "ok"

    def test_html_response_rejected(self):
        response = make_response(
            b"<html>error</html>",
            headers={"Content-Type": "text/html"},
        )
        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")
        assert content is None
        assert status == "failed"

    def test_corrupt_image_rejected(self):
        response = make_response(b"not an image")
        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")
        assert content is None
        assert status == "failed"

    def test_square_image_accepted(self):
        content = make_jpeg(400, 400)
        response = make_response(content)
        with patch("x2b.requests.get", return_value=response):
            result, status = download_thumbnail("https://img.example/x.jpg")
        assert result == content
        assert status == "ok"

    def test_small_image_accepted(self):
        content = make_jpeg(16, 16)
        response = make_response(content)
        with patch("x2b.requests.get", return_value=response):
            result, status = download_thumbnail("https://img.example/x.jpg")
        assert result == content
        assert status == "ok"

    def test_oversized_valid_image_resized(self):
        content = make_large_jpeg()
        response = make_response(content)
        with patch("x2b.requests.get", return_value=response):
            result, status = download_thumbnail("https://img.example/x.jpg")
        assert result is not None
        assert status == "resized"
        assert len(result) <= BSKY_MAX_THUMBNAIL_BYTES

    def test_oversized_body_rejected_before_reading_all(self):
        # 上限を超えるContent-Lengthでも安全に失敗する（例外を上げない）
        response = make_response(
            b"x" * (x2b.MEDIA_MAX_BYTES + 1),
        )
        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")
        assert content is None
        assert status == "failed"

    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "http://localhost/x.jpg",
            "http://127.0.0.1/x.jpg",
            "http://10.0.0.1/x.jpg",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/x.jpg",
            "http://[::ffff:127.0.0.1]/x.jpg",
            "https://user:pass@example.com/x.jpg",
        ],
    )
    def test_unsafe_urls_rejected(self, url):
        assert is_safe_remote_url(url) is False

    def test_public_https_url_allowed(self):
        assert is_safe_remote_url("https://example.com/x.jpg") is True


# ============================================================
# リトライ
# ============================================================

class TestRetry:

    def test_403_not_retried(self):
        response = make_response(status=403)
        with patch("x2b.requests.get", return_value=response) as mock_get:
            content, status = download_thumbnail("https://img.example/x.jpg")
        assert content is None
        assert status == "failed"
        assert mock_get.call_count == 1

    def test_429_retried_with_retry_after(self):
        too_many = make_response(
            status=429,
            headers={"Retry-After": "0"},
        )
        ok = make_response(make_jpeg())
        sleeps = []

        with patch(
            "x2b.requests.get", side_effect=[too_many, ok]
        ) as mock_get, patch(
            "x2b.time.sleep", side_effect=lambda s: sleeps.append(s)
        ):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is not None
        assert status == "ok"
        assert mock_get.call_count == 2
        assert sleeps == [0.0]

    def test_5xx_retried(self):
        error = make_response(status=503)
        ok = make_response(make_jpeg())

        with patch(
            "x2b.requests.get", side_effect=[error, ok]
        ) as mock_get, patch("x2b.time.sleep"):
            content, _status = download_thumbnail("https://img.example/x.jpg")

        assert content is not None
        assert mock_get.call_count == 2

    def test_timeout_retried(self):
        ok = make_response(make_jpeg())

        with patch(
            "x2b.requests.get",
            side_effect=[requests.Timeout("slow"), ok],
        ) as mock_get, patch("x2b.time.sleep"):
            content, _status = download_thumbnail("https://img.example/x.jpg")

        assert content is not None
        assert mock_get.call_count == 2

    def test_connection_error_bounded(self):
        with patch(
            "x2b.requests.get",
            side_effect=requests.ConnectionError("boom"),
        ) as mock_get, patch("x2b.time.sleep"):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is None
        assert status == "failed"
        assert mock_get.call_count == x2b.MEDIA_RETRIES + 1


# ============================================================
# 独自サムネイル生成
# ============================================================

class TestGeneratedCard:

    def test_generated_card_is_valid_jpeg(self):
        content = generate_card_thumbnail(make_post(text="hello"))
        assert content is not None
        image = Image.open(io.BytesIO(content))
        assert image.format == "JPEG"
        assert image.size == (card_image.CARD_WIDTH, card_image.CARD_HEIGHT)
        assert len(content) <= BSKY_MAX_THUMBNAIL_BYTES

    def test_long_japanese_text_and_emoji(self):
        text = ("日本語の長い投稿です。🎉 改行も含みます。\n" * 40)
        content = generate_card_thumbnail(make_post(text=text))
        assert content is not None
        Image.open(io.BytesIO(content)).load()

    def test_invalid_icon_does_not_stop_generation(self):
        content = generate_card_thumbnail(
            make_post(),
            icon_content=b"not an image",
        )
        assert content is not None

    def test_font_missing_falls_back(self, monkeypatch):
        monkeypatch.delenv("X2B_CARD_FONT", raising=False)
        monkeypatch.setattr(card_image, "FONT_CANDIDATES", ())
        card_image.load_font.cache_clear()
        try:
            content = generate_card_thumbnail(
                make_post(text="日本語 fallback")
            )
        finally:
            card_image.load_font.cache_clear()

        assert content is not None
        Image.open(io.BytesIO(content)).load()

    def test_deterministic_within_environment(self):
        post = make_post(text="same input")
        first = generate_card_thumbnail(post)
        second = generate_card_thumbnail(post)
        assert first == second


# ============================================================
# フォールバック統合
# ============================================================

class TestPrepareThumbnail:

    def test_photo_selected(self):
        post = make_post(
            media=[{"type": "photo", "url": "https://img.example/p.jpg"}]
        )
        response = make_response(make_jpeg())

        with patch("x2b.requests.get", return_value=response):
            result = prepare_thumbnail(post, {})

        assert result.kind == "x_photo"
        assert result.status == "ok"

    def test_generated_when_only_profile_icon_ogp(self):
        post = make_post()
        ogp = {
            "valid": True,
            "image": (
                "https://pbs.twimg.com/profile_images/1/icon_400x400.jpg"
            ),
        }

        # アイコン取得だけ成功させ、OGP画像は候補から除外されることを確認
        icon = make_jpeg(400, 400)
        with patch("x2b.requests.get", return_value=make_response(icon)):
            result = prepare_thumbnail(post, ogp)

        assert result.kind == "generated"
        assert result.content is not None

    def test_none_when_everything_fails(self):
        post = make_post()
        with patch(
            "x2b.download_thumbnail", return_value=(None, "failed")
        ), patch(
            "x2b.generate_card_thumbnail", return_value=None
        ):
            result = prepare_thumbnail(post, {})

        assert result.content is None
        assert result.status == "failed"


# ============================================================
# Embed構築
# ============================================================

class TestCreateExternalEmbed:

    def test_metadata_used_for_title_and_description(self):
        client = MagicMock()
        client.upload_blob.return_value = make_upload_response(b"x" * 10)

        embed = create_external_embed(
            client,
            "https://x.com/a/status/1",
            {"title": "X", "description": ""},
            None,
            metadata={
                "title": "Author (@author)",
                "description": "post body",
            },
            thumbnail=ThumbnailResult(
                make_jpeg(), "generated", "generated"
            ),
        )

        assert embed.external.title == "Author (@author)"
        assert embed.external.description == "post body"
        assert embed.external.thumb is not None

    def test_upload_failure_keeps_post(self):
        client = MagicMock()
        client.upload_blob.side_effect = RuntimeError("boom")

        embed = create_external_embed(
            client,
            "https://x.com/a/status/1",
            {"title": "T", "description": "D"},
            None,
            metadata={"title": "T", "description": "D"},
            thumbnail=ThumbnailResult(make_jpeg(), "generated", "generated"),
        )

        assert embed.external.thumb is None


# ============================================================
# ログの機密情報除去
# ============================================================

class TestLogRedaction:

    def test_signed_url_secrets_removed(self):
        url = (
            "https://cdn.example/x.jpg?"
            "X-Amz-Signature=SECRET&X-Amz-Credential=CRED"
            "&token=TOKEN&format=jpg&name=medium"
        )
        redacted = redact_url(url)

        assert "SECRET" not in redacted
        assert "CRED" not in redacted
        assert "TOKEN" not in redacted
        assert "format=jpg" in redacted
        assert "name=medium" in redacted

    def test_log_event_does_not_print_secrets(self, capsys):
        log_event(
            "test",
            url=(
                "https://cdn.example/x.jpg?"
                "X-Amz-Signature=SECRET&token=TOKEN"
            ),
        )
        out = capsys.readouterr().out
        assert "SECRET" not in out
        assert "TOKEN" not in out
        assert "event=test" in out


# ============================================================
# リダイレクト検証
# ============================================================

class TestRedirects:

    def test_safe_redirect_followed(self):
        redirect = make_response(
            status=302,
            headers={"Location": "https://img.example/final.jpg"},
            url="https://img.example/start.jpg",
        )
        final = make_response(
            make_jpeg(),
            url="https://img.example/final.jpg",
        )

        with patch(
            "x2b.requests.get", side_effect=[redirect, final]
        ) as mock_get:
            content, status = download_thumbnail(
                "https://img.example/start.jpg"
            )

        assert content is not None
        assert status == "ok"
        assert mock_get.call_count == 2

    def test_unsafe_redirect_rejected(self):
        redirect = make_response(
            status=302,
            headers={"Location": "http://127.0.0.1/secret"},
            url="https://img.example/start.jpg",
        )

        with patch(
            "x2b.requests.get", return_value=redirect
        ) as mock_get:
            content, status = download_thumbnail(
                "https://img.example/start.jpg"
            )

        assert content is None
        assert status == "failed"
        # 危険なリダイレクト先は取得しない
        assert mock_get.call_count == 1

    def test_redirect_limit(self):
        def redirect_response(*_args, **_kwargs):
            return make_response(
                status=302,
                headers={"Location": "https://img.example/next.jpg"},
            )

        with patch(
            "x2b.requests.get", side_effect=redirect_response
        ) as mock_get:
            content, status = download_thumbnail(
                "https://img.example/start.jpg"
            )

        assert content is None
        assert status == "failed"
        assert mock_get.call_count == x2b.MEDIA_MAX_REDIRECTS + 1


# ============================================================
# 汎用タイトルの最終防衛
# ============================================================

class TestGenericTitleNeverUsed:

    def test_metadata_title_x_is_replaced_by_url(self):
        client = MagicMock()

        embed = create_external_embed(
            client,
            "https://x.com/a/status/1",
            {"title": "X", "description": ""},
            None,
            metadata={"title": "X", "description": "body"},
        )

        assert embed.external.title == "https://x.com/a/status/1"

    def test_legacy_embed_does_not_use_x_title(self):
        client = MagicMock()

        embed = create_external_embed(
            client,
            "https://x.com/a/status/1",
            {"title": "X", "description": ""},
            None,
        )

        assert embed.external.title == "https://x.com/a/status/1"

    def test_ogp_card_candidate_used_when_valid(self):
        post = make_post()
        ogp = {
            "valid": True,
            "image": "https://pbs.twimg.com/media/card.jpg",
        }
        response = make_response(make_jpeg())

        with patch("x2b.requests.get", return_value=response):
            result = prepare_thumbnail(post, ogp)

        assert result.kind == "ogp_card"


# ============================================================
# 追加の異常系（レビュー指摘 F2/F4/F6/F10）
# ============================================================

class TestAdditionalEdgeCases:

    def test_mid_stream_error_does_not_raise(self):
        response = make_response(b"")

        def broken_iter(*_args, **_kwargs):
            raise requests.exceptions.ChunkedEncodingError("broken stream")

        response.iter_content = broken_iter

        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is None
        assert status == "failed"

    def test_pixel_limit_rejected(self, monkeypatch):
        monkeypatch.setattr(x2b, "MEDIA_MAX_PIXELS", 100)
        response = make_response(make_jpeg(20, 20))

        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is None
        assert status == "failed"

    def test_dimension_limit_rejected(self, monkeypatch):
        monkeypatch.setattr(x2b, "MEDIA_MAX_DIMENSION", 50)
        response = make_response(make_jpeg(100, 10))

        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is None
        assert status == "failed"

    def test_json_content_type_rejected(self):
        response = make_response(
            make_jpeg(),
            headers={"Content-Type": "application/json"},
        )

        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is None
        assert status == "failed"

    def test_error_log_redacts_url_query(self):
        error = requests.HTTPError(
            "404 Client Error for url: "
            "https://cdn.example/x.jpg?X-Amz-Signature=SECRET&token=TOKEN"
        )
        message = x2b.format_error_for_log(error)
        assert "SECRET" not in message
        assert "TOKEN" not in message

    def test_twitter_image_used_when_og_missing(self):
        html = b"""
        <html><head>
        <meta name="twitter:title" content="Author on X">
        <meta name="twitter:description" content="body">
        <meta name="twitter:image" content="https://pbs.twimg.com/media/x.jpg">
        </head></html>
        """
        response = make_response(
            html,
            headers={"Content-Type": "text/html"},
            url="https://x.com/a/status/1",
        )
        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["valid"] is True
        assert ogp["image"] == "https://pbs.twimg.com/media/x.jpg"

    def test_empty_consumed_stream_does_not_raise(self):
        response = make_response(b"")
        response._content = False
        response._content_consumed = True

        with patch("x2b.requests.get", return_value=response):
            content, status = download_thumbnail("https://img.example/x.jpg")

        assert content is None
        assert status == "failed"

    def test_ogp_body_limit_and_close(self):
        response = make_response(
            b"x" * (x2b.OGP_MAX_BYTES + 1),
            headers={"Content-Type": "text/html"},
            url="https://x.com/a/status/1",
        )
        response.close = MagicMock()

        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["valid"] is False
        assert ogp["reason"] == "request_failed"
        response.close.assert_called()

    def test_ogp_uses_meta_charset_over_default_latin1(self):
        html = (
            '<html><head><meta charset="utf-8">'
            '<meta property="og:title" content="日本語タイトル">'
            '<meta property="og:description" content="説明">'
            '</head></html>'
        ).encode("utf-8")
        response = make_response(
            html,
            headers={"Content-Type": "text/html"},
            url="https://x.com/a/status/1",
        )
        # requestsはcharset指定なしのtext/*にISO-8859-1を既定値として入れる
        response.encoding = "ISO-8859-1"

        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["title"] == "日本語タイトル"


    @pytest.mark.parametrize(
        "content_type, expected",
        [
            ("text/html; charset=utf-8", "utf-8"),
            ("text/html; charset=UTF-8", "UTF-8"),
            ('text/html; charset="shift_jis"', "shift_jis"),
            ("text/html", None),
            ("text/html; charset=", None),
            ("application/json; charset=utf-16", "utf-16"),
        ],
    )
    def test_declared_charset_parsing(self, content_type, expected):
        assert x2b._declared_charset(content_type) == expected

    def test_header_charset_wins_over_meta(self):
        html = (
            '<html><head><meta charset="utf-8">'
            '<meta property="og:title" content="Café">'
            '<meta property="og:description" content="desc">'
            '</head></html>'
        ).encode("latin-1")
        response = make_response(
            html,
            headers={"Content-Type": "text/html; charset=iso-8859-1"},
            url="https://x.com/a/status/1",
        )

        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["title"] == "Café"

    def test_invalid_charset_falls_back_safely(self):
        response = make_response(
            b"<html><head><title>X</title></head></html>",
            headers={"Content-Type": "text/html; charset=no-such-codec"},
            url="https://x.com/a/status/1",
        )

        with patch("x2b.requests.get", return_value=response):
            ogp = get_ogp("https://x.com/a/status/1")

        assert ogp["valid"] is False
