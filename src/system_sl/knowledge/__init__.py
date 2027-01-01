"""Turn visited links into per-link notes and a maintained index."""

from system_sl.knowledge.collector import collect_links
from system_sl.knowledge.pipeline import default_knowledge_dir, process_chats, process_links

__all__ = ["collect_links", "default_knowledge_dir", "process_chats", "process_links"]
