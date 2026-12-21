"""Website crawling foundation (Stage 3.4).

Discovers page URLs of approved, active website sources: crawl configuration, SSRF-safe
fetching, robots.txt, sitemaps, internal links, crawl jobs and a discovered-page registry.

Out of scope here: content extraction, parsing, chunking, embeddings, Qdrant. Nothing in this
package stores page content or creates knowledge documents or versions.
"""
