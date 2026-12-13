"""felix-perp-ai: LLM 交易助理旁路服务（纯标准库实现）。

设计约定：
- 与 felix-perp-engine/python/market_data 保持一致：只用 Python 标准库，零第三方依赖。
- 本服务是"旁路消费者"，不侵入撮合/结算/合约核心。
- 所有写操作必须经"草稿 -> 用户确认"闸门，AI 永不持有私钥。
"""

__all__ = ["__version__"]
__version__ = "0.1.0"
