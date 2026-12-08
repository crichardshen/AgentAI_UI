"""PolicyGuard：模式白名单、yolo 三层拦截与启动参数守门（M2 4.5 / M2-07）。

原则：**只减不增**——Web 端永不扩大 CLI 授予的权限。
- 模式：``allowed = CLI 返回模式 ∩ {default, auto_edit, plan}``；CLI 未返回时仅 ``{default}``；
- yolo：UI/API/进程模板三层不出现 ``--yolo``/``-y``；命中托管 ``disableYoloMode`` 时进永久黑名单；
- 参数：启动 argv 由服务端模板生成，禁止透传高危/自由参数，绝不拼接 shell。
"""

from __future__ import annotations

from typing import Any

from agent_desk.errors import AppError

# 内部审批模式（信封）↔ ACP modeId（驼峰）。
MODE_ID_MAP = {"plan": "plan", "auto_edit": "autoEdit", "default": "default"}
ALLOWED_INTERNAL_MODES = ("default", "auto_edit", "plan")
CLI_MODE_TO_INTERNAL = {v: k for k, v in MODE_ID_MAP.items()}

# 永不透传的高危/自由参数（4.5）。
FORBIDDEN_FLAGS = frozenset({
    "--yolo", "-y",
    "--skip-trust",
    "--raw-output",
    "--admin-policy",
    "--policy",
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-skip-permissions",
})

# yolo 的三个禁用层（UI / API / 进程模板）。
YOLO_LAYERS = ("ui", "api", "process")


class PolicyGuard:
    """无状态守门器；能力面输入来自 CLI 与托管探测。"""

    def __init__(self, *, mode_catalog: dict[str, Any] | None = None) -> None:
        self._mode_catalog: dict[str, Any] | None = mode_catalog

    # ---- 模式 -----------------------------------------------------------
    def set_mode_catalog(self, modes: dict[str, Any] | None) -> None:
        """记录 CLI ``session/new`` 返回的 ``modes``（含 availableModes/currentModeId）。"""
        self._mode_catalog = modes

    def mode_catalog(self) -> dict[str, Any] | None:
        return self._mode_catalog

    def allowed_modes(self) -> list[str]:
        """返回内部模式名列表：CLI 返回 ∩ 允许集；无信息时仅 ``{default}``。"""
        modes = self._mode_catalog or {}
        available = modes.get("availableModes")
        if not isinstance(available, list):
            # CLI 未返回模式列表（或未建会话）→ 仅 default。
            return ["default"]
        result: list[str] = []
        for item in available:
            mode_id = item.get("id") if isinstance(item, dict) else item
            internal = CLI_MODE_TO_INTERNAL.get(str(mode_id))
            if internal and internal not in result:
                result.append(internal)
        if "default" not in result:
            result.insert(0, "default")
        return result

    def validate_mode(self, mode: str | None) -> str:
        """校验运行时模式切换：必须在 ``ALLOWED_INTERNAL_MODES`` 且 CLI 允许。"""
        if mode is None:
            return "default"
        if mode not in ALLOWED_INTERNAL_MODES or mode not in self.allowed_modes():
            raise AppError("MODE_NOT_ALLOWED",
                           f"审批模式 {mode!r} 不在允许集合内",
                           detail={"requested": mode, "allowed": self.allowed_modes()})
        return mode

    @staticmethod
    def validate_creation_mode(mode: str | None) -> str:
        """校验会话创建时提交的模式：仅检查是否在内部允许集内。

        创建会话时 CLI 尚未启动，无法判断 CLI 是否支持某模式；此处只做基本白名单校验，
        运行时切换再由 :meth:`validate_mode` 结合 CLI 能力面二次守门。
        """
        if mode is None:
            return "default"
        if mode not in ALLOWED_INTERNAL_MODES:
            raise AppError("MODE_NOT_ALLOWED",
                           f"审批模式 {mode!r} 不在允许集合内",
                           detail={"requested": mode,
                                   "allowed": list(ALLOWED_INTERNAL_MODES)})
        return mode

    # ---- 启动参数 -------------------------------------------------------
    def build_argv(self, argv: list[str]) -> list[str]:
        """校验并返回安全 argv；命中黑名单或自由参数抛 ``INVALID_PARAM``。"""
        self.assert_safe_args(argv)
        return list(argv)

    @staticmethod
    def assert_safe_args(argv: list[str]) -> None:
        for arg in argv:
            token = arg.split("=", 1)[0]
            if token in FORBIDDEN_FLAGS:
                raise AppError("INVALID_PARAM", f"禁止透传参数 {token}",
                               detail={"flag": token})
            # 自由形式 --xxx 一律拒绝（仅允许模板内的固定参数）。
            if token.startswith("--") and token not in _TEMPLATE_ALLOWED:
                raise AppError("INVALID_PARAM", f"未在允许列表内的参数 {token}",
                               detail={"flag": token})

    @staticmethod
    def yolo_blocked() -> bool:
        """yolo 是否永久禁用（三层始终禁用；托管信号为双保险）。"""
        return True


# 服务端模板允许的参数（--acp 由 runtime 追加）。
_TEMPLATE_ALLOWED = frozenset({"--acp"})
