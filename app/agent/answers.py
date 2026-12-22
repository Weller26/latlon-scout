from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

NonemptyText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]


class SourceRequest(BaseModel):
    """Data source and completeness requirements stated in the question."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal[
        "osm",
        "osm_sqlite",
        "osm_geojson",
        "overpass",
        "osrm",
        "valhalla",
        "osm_transit",
        "2gis",
        "unsupported",
    ] | None = Field(description="Explicitly requested data source, or null.")
    requires_complete_inventory: bool = Field(
        description="Whether the question requires exhaustive coverage."
    )

    @field_validator("provider", mode="before")
    @classmethod
    def normalize_null_provider(cls, value: object) -> object:
        """Convert stringified null placeholders from LLMs into None."""
        if isinstance(value, str) and value.strip().lower() in {"", "none", "null"}:
            return None
        return value


class PlaceSelection(BaseModel):
    status: Literal["found", "empty", "unsupported", "error"] = Field(
        description="Found places, empty search, unsupported request or error."
    )
    place_ids: list[NonemptyText] = Field(
        description="Tool IDs of all recommended places, in answer order."
    )

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if (self.status == "found") != bool(self.place_ids):
            raise ValueError("Status 'found' requires IDs, others forbid IDs.")
        if len(set(self.place_ids)) != len(self.place_ids):
            raise ValueError("Place IDs must be unique.")
        return self


class PlaceAnswer(PlaceSelection):
    """Final answer with IDs for each place recommended in the text."""

    text: NonemptyText = Field(description="Answer in the user's language.")
