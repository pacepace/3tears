"""smoke tests for the media interfaces public surface."""

from __future__ import annotations

import dataclasses

import pytest

import threetears.interfaces.media as media


class TestPublicSurface:
    def test_all_symbols_importable(self) -> None:
        for name in media.__all__:
            assert getattr(media, name) is not None

    def test_generated_image_is_a_dataclass(self) -> None:
        image = media.GeneratedImage(data=b"png-bytes", mime_type="image/png")
        assert image.width is None
        assert image.metadata is None

    def test_backend_protocol_is_runtime_checkable(self) -> None:
        class _Backend:
            async def generate(
                self,
                prompt: str,
                *,
                style: str | None = None,
                source_image: bytes | None = None,
                source_mime_type: str | None = None,
            ) -> media.GeneratedImage:
                return media.GeneratedImage(data=b"", mime_type="image/png")

        assert isinstance(_Backend(), media.ImageGenerationBackend)

    def test_a_presigned_upload_keeps_its_url_out_of_the_repr_and_is_frozen(self) -> None:
        signed = media.PresignedUpload(url="https://signed.example/secret-signature", headers={"x-signed": "1"})
        assert "secret-signature" not in repr(signed)
        assert signed.headers == {"x-signed": "1"}
        with pytest.raises(dataclasses.FrozenInstanceError):
            signed.url = "https://elsewhere.example/"  # type: ignore[misc]
