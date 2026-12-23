"""Structure-aware chunking of extracted document text (Stage 3.6).

Input: a successful ``knowledge_extractions`` row (its verified normalised text and structured
metadata document). Output: an append-only *chunking run* and its ``knowledge_chunks``.
Nothing here approves, activates, embeds, indexes or changes a version's status.
"""
