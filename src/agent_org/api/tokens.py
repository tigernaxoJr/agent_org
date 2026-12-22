"""Access tokens for the agent API. The board keeps only their hashes."""

import re
import secrets
from hashlib import sha256

from agent_org.board import Board

TOKEN_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def issue_token(store: Board, name: object) -> str:
    """Create a named token and return it. It cannot be read again."""
    if not isinstance(name, str) or not TOKEN_NAME.fullmatch(name):
        raise ValueError("名稱只能用小寫英文、數字和連字號，最多 32 字，例如 claude-code。")
    token = f"org_{secrets.token_urlsafe(32)}"
    if not store.add_api_token(name, token_hash(token)):
        raise FileExistsError(f"已經有名為 {name} 的權杖，請換一個名稱或先撤銷它。")
    return token
