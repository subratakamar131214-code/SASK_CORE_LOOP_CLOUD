"""On-demand artifact synthesis and update-in-place evolution."""

from .artifact_evolver import (
    ARTIFACT_KINDS,
    KIND_FAMILIES,
    ArtifactEvolver,
    ArtifactFactory,
    evolve_artifact,
)

__all__ = [
    "ARTIFACT_KINDS",
    "ArtifactEvolver",
    "ArtifactFactory",
    "KIND_FAMILIES",
    "evolve_artifact",
]
