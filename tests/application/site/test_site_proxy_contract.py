"""
验证站点 Schema 与 ORM 模型对站点级代理开关的契约描述。

`Site.proxy` 是三态的：关闭时浏览器仿真与 cfsolve 真的直连、不回退全局代理；开启或未指定时按入参形状解析。
描述文案是这条语义唯一对外可见的说明，Schema 字段描述与 ORM 列的源注释必须说同一件事。
"""

import inspect

from app.db.models.site import Site as SiteModel
from app.schemas.site import Site

_TRI_STATE_MARKERS = ("0", "直连", "不回退全局代理")
_BACKEND_MARKERS = ("cfsolve", "全局代理")


def test_site_schema_proxy_field_describes_three_state_semantics() -> None:
    """
    Schema 字段描述写明 0 表示明确直连且不回退全局代理。
    """
    description = Site.model_fields["proxy"].description or ""

    assert description
    for marker in _TRI_STATE_MARKERS:
        assert marker in description, f"Site.proxy 描述缺少「{marker}」：{description}"
    for marker in _BACKEND_MARKERS:
        assert marker in description, f"Site.proxy 描述未点明后端与回退语义：{description}"


def test_site_model_proxy_column_comment_describes_three_state_semantics() -> None:
    """
    ORM 列的源注释与 Schema 字段描述保持同一套三态说明。
    """
    source = inspect.getsource(SiteModel)
    schema_description = Site.model_fields["proxy"].description or ""
    # 仓储约定不写 SQLAlchemy 列 comment，列说明就是紧贴 `proxy` 列声明上方的那段连续源注释。
    lines = source.splitlines()
    proxy_index = next(i for i, line in enumerate(lines) if line.strip().startswith("proxy: Mapped"))
    comment_index = proxy_index
    while comment_index > 0 and lines[comment_index - 1].strip().startswith("#"):
        comment_index -= 1
    column_comment = " ".join(line.strip().lstrip("#").strip() for line in lines[comment_index:proxy_index])

    assert column_comment
    for marker in _TRI_STATE_MARKERS:
        assert marker in column_comment, f"Site.proxy 列注释缺少「{marker}」：{column_comment}"
    for marker in _BACKEND_MARKERS:
        assert marker in column_comment or marker in schema_description, (
            f"三态说明应点明浏览器仿真与 cfsolve 直连、不回退全局代理：{column_comment!r}"
        )
