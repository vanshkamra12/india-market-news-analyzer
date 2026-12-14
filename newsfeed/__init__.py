"""newsfeed — Indian market news ingestion daemon.

Three layers: ARTICLE (raw, immutable) -> STORY (deduplication) -> EVENT (real-world
occurrence). See newsfeed/migrations/001_initial.sql for the mutability contract.
"""

__version__ = "0.1.0"
