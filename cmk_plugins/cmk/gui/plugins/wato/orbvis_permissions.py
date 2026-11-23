# OrbVis permission declarations for Checkmk 2.4+
# Installed via MKP to: local/lib/check_mk/gui/plugins/wato/orbvis_permissions.py

import json
import os
import pathlib

try:
    from cmk.gui.i18n import _, _l
    from cmk.gui.permissions import (
        declare_permission,
        declare_permission_section,
        permission_registry,
    )

    _BOARDS_DIR = pathlib.Path(os.environ.get("OMD_ROOT", "")) / "var" / "orbvis" / "boards"

    declare_permission_section("orbvis", _("OrbVis"), prio=75)

    declare_permission(
        "orbvis.use",
        _l("Use OrbVis"),
        _l("Allows the user to access OrbVis at all."),
        ["admin", "user"],
    )
    declare_permission(
        "orbvis.view_all",
        _l("View all boards"),
        _l("Grants read access to all OrbVis boards."),
        ["admin", "user"],
    )
    declare_permission(
        "orbvis.edit_all",
        _l("Edit all boards"),
        _l(
            "Grants write access to all OrbVis boards. Allows creating, modifying and deleting boards."
        ),
        ["admin"],
    )
    declare_permission(
        "orbvis.configure",
        _l("Configure OrbVis"),
        _l(
            "Grants access to OrbVis general settings, connections and images. "
            "Shows the corresponding entries in the OrbVis main menu."
        ),
        ["admin"],
    )

    def _board_permissions() -> dict[str, tuple[str, str, list[str]]]:
        """Per-board view/edit permissions by name: (title, description, default roles).

        A board name given twice keeps its last file, as re-declaring did.
        """
        result: dict[str, tuple[str, str, list[str]]] = {}
        if not _BOARDS_DIR.is_dir():
            return result
        for p in sorted(_BOARDS_DIR.glob("*.json")):
            if p.stem.startswith("demo-") or p.stem == "demo":
                continue
            try:
                data = json.loads(p.read_text())
                name = data.get("name") or p.stem
                alias = data.get("alias") or name
            except Exception:
                name = p.stem
                alias = p.stem
            result[f"view_{name}"] = (
                f"OrbVis: View board '{alias}'",
                f"Grants read access to the OrbVis board '{alias}'.",
                ["admin", "user"],
            )
            result[f"edit_{name}"] = (
                f"OrbVis: Edit board '{alias}'",
                f"Grants write access to the OrbVis board '{alias}'.",
                ["admin"],
            )
        return result

    try:
        from cmk.gui.permissions import declare_dynamic_permissions

        _HAS_DECLARE_DYNAMIC = True
    except ImportError:
        _HAS_DECLARE_DYNAMIC = False

    if _HAS_DECLARE_DYNAMIC:
        _declared_board_perms: set[str] = set()

        def _declare_board_permissions() -> None:
            # Unregister only previously declared per-board permissions so deleted
            # boards disappear from the WATO roles UI without an Apache restart.
            for key in _declared_board_perms:
                permission_registry.unregister(key)
            _declared_board_perms.clear()
            for name, (title, description, defaults) in _board_permissions().items():
                declare_permission(f"orbvis.{name}", title, description, defaults)
                _declared_board_perms.add(f"orbvis.{name}")

        declare_dynamic_permissions(_declare_board_permissions)
    else:
        # Newer builds ask a provider for the permissions instead.
        from cmk.gui.permissions import (
            Permission,
            dynamic_permission_registry,
            permission_section_registry,
        )

        def _provide_board_permissions() -> list[Permission]:
            section = permission_section_registry["orbvis"]
            return [
                Permission(
                    section=section,
                    name=name,
                    title=title,
                    description=description,
                    defaults=defaults,
                )
                for name, (title, description, defaults) in _board_permissions().items()
            ]

        dynamic_permission_registry.register("orbvis", _provide_board_permissions)

except Exception:
    pass
