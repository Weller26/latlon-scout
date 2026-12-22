import pytest
from pydantic import ValidationError

from app.agent.answers import PlaceAnswer, PlaceSelection, SourceRequest


class TestSourceRequest:
    def test_valid_request(self) -> None:
        req = SourceRequest(provider="2gis", requires_complete_inventory=True)
        assert req.provider == "2gis"
        assert req.requires_complete_inventory is True

    def test_allows_null_provider(self) -> None:
        req = SourceRequest(provider=None, requires_complete_inventory=False)
        assert req.provider is None

    @pytest.mark.parametrize("raw_provider", ["None", " none ", "null", "NULL", "", "  "])
    def test_normalizes_string_null_provider_to_none(self, raw_provider: str) -> None:
        req = SourceRequest.model_validate(
            {"provider": raw_provider, "requires_complete_inventory": False}
        )
        assert req.provider is None

    def test_rejects_unknown_provider_string(self) -> None:
        with pytest.raises(ValidationError):
            SourceRequest.model_validate(
                {"provider": "yandex", "requires_complete_inventory": False}
            )

    def test_forbids_extra_fields(self) -> None:
        with pytest.raises(ValidationError):
            SourceRequest.model_validate(
                {
                    "provider": "osm",
                    "requires_complete_inventory": False,
                    "unexpected": True,
                }
            )


class TestPlaceSelection:
    def test_found_with_unique_ids(self) -> None:
        sel = PlaceSelection(status="found", place_ids=["a", "b"])
        assert sel.place_ids == ["a", "b"]

    @pytest.mark.parametrize("status", ["empty", "unsupported", "error"])
    def test_non_found_allows_empty_ids(self, status: str) -> None:
        sel = PlaceSelection(status=status, place_ids=[])
        assert sel.status == status

    def test_found_requires_ids(self) -> None:
        with pytest.raises(ValidationError):
            PlaceSelection(status="found", place_ids=[])

    @pytest.mark.parametrize("status", ["empty", "unsupported", "error"])
    def test_non_found_forbids_ids(self, status: str) -> None:
        with pytest.raises(ValidationError):
            PlaceSelection(status=status, place_ids=["osm:node:1"])

    def test_rejects_duplicate_ids(self) -> None:
        with pytest.raises(ValidationError):
            PlaceSelection(status="found", place_ids=["a", "a"])

    def test_rejects_blank_id(self) -> None:
        with pytest.raises(ValidationError):
            PlaceSelection(status="found", place_ids=["   "])


class TestPlaceAnswer:
    def test_strips_text(self) -> None:
        ans = PlaceAnswer(status="empty", place_ids=[], text="  Ничего не найдено  ")
        assert ans.text == "Ничего не найдено"

    def test_rejects_blank_text(self) -> None:
        with pytest.raises(ValidationError):
            PlaceAnswer(status="empty", place_ids=[], text="   ")
