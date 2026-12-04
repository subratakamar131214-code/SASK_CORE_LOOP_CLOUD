"""Constraint-to-creation compiler package for SASK v2.0.

Turns fictional and science-fiction premises into bounded, testable engineering
programs. See :mod:`compiler.fiction_to_engineering` for the engine. Nothing here
claims that a fictional effect alters physical reality.
"""

from .fiction_to_engineering import (
    DEFAULT_BUDGETS,
    DISCLAIMER,
    DOMAIN_ORDER,
    DOMAIN_SPECS,
    FictionToEngineeringCompiler,
    METHOD_ORDER,
    METHOD_TEMPLATES,
    PROV_ENGINEERING,
    PROV_FORMAL,
    PROV_METHOD,
    PROV_REAL,
    PROV_SIM,
    SCHEMA_VERSION,
)

__all__ = [
    "DEFAULT_BUDGETS",
    "DISCLAIMER",
    "DOMAIN_ORDER",
    "DOMAIN_SPECS",
    "FictionToEngineeringCompiler",
    "METHOD_ORDER",
    "METHOD_TEMPLATES",
    "PROV_ENGINEERING",
    "PROV_FORMAL",
    "PROV_METHOD",
    "PROV_REAL",
    "PROV_SIM",
    "SCHEMA_VERSION",
]
