"""Deep-research crawling: page fetching, browser detection, and the worker.

This package is split from the chatbot so the standalone research worker
(B2 packaging) can import it without pulling in the LLM stack. The chatbot
tools are thin wrappers in ``chatbot/web_fetch.py`` and
``chatbot/deep_research.py``.
"""