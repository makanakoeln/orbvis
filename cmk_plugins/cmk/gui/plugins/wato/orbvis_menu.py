# OrbVis – main navigation bar entry (after Setup)
# Supports Checkmk 2.4, 2.5, and 2.6+

import os
import pathlib

try:
    from cmk.ccc.site import url_prefix as _url_prefix
except ImportError:
    from cmk.utils.site import url_prefix as _url_prefix  # CMK 2.3


_OMD_ROOT = pathlib.Path(os.environ.get("OMD_ROOT", ""))
_LOCAL_INSTALL_MARKER = _OMD_ROOT / "etc" / "apache" / "conf.d" / "orbvis.conf"


def _is_local_install() -> bool:
    """Whether OrbVis is installed on this OMD site.

    The plugin file itself may have been pushed here by the WATO replication
    snapshot from a central site that runs OrbVis — in that case there's no
    local backend to link to, so registering a main-menu entry would render
    a button that 404s on every click. Use the Apache vhost drop-in (etc/
    apache/conf.d/orbvis.conf) as the install marker since it sits outside
    the replication paths and is only written by install_cmk.sh / orbvis-setup.
    """
    return _LOCAL_INSTALL_MARKER.is_file()


class _SelfActive(str):
    """str subclass where appending '_active' returns the icon itself.

    CMK constructs the nav-bar active-state icon as ``popup_trigger.icon + "_active"``.
    Using this class as the icon name makes that expression return the original icon
    instead of a non-existing ``*_active`` variant, avoiding the placeholder fallback.
    """

    def __add__(self, other: object) -> "_SelfActive":
        if other == "_active":
            return self
        return type(self)(str.__add__(self, str(other)))


try:
    from cmk.gui.logged_in import user as _cmk_user

    _HAS_CMK_USER = True
except ImportError:
    try:
        from cmk.gui.globals import user as _cmk_user  # type: ignore[no-redef]

        _HAS_CMK_USER = True
    except ImportError:
        _HAS_CMK_USER = False


def _user_may_use() -> bool:
    if not _HAS_CMK_USER:
        return True
    try:
        return _cmk_user.may("orbvis.use")
    except Exception:
        return True


def _user_may_configure() -> bool:
    """Gate for the admin menu entries (Settings, Connections, Images).

    Checked against the dedicated `orbvis.configure` permission whose default
    is `["admin"]` only. Any role can be toggled in WATO.
    """
    if not _HAS_CMK_USER:
        return False
    try:
        return _cmk_user.may("orbvis.configure")
    except Exception:
        return False


try:
    # Checkmk 2.4
    from cmk.gui.i18n import _
    from cmk.gui.main_menu import mega_menu_registry
    from cmk.gui.sidebar.main_menu import MainMenuRenderer as _Renderer24
    from cmk.gui.type_defs import MegaMenu, TopicMenuItem, TopicMenuTopic

    def _orbvis_topics_24() -> list:
        if not _is_local_install() or not _user_may_use():
            return []
        items = [
            TopicMenuItem(
                name="orbvis_boards",
                title=_("Boards"),
                url=f"{_url_prefix()}orbvis/",
                sort_index=10,
                icon="save_dashboard",
            ),
        ]
        if _user_may_configure():
            items += [
                TopicMenuItem(
                    name="orbvis_settings",
                    title=_("Settings"),
                    url=f"{_url_prefix()}orbvis/#/admin/settings",
                    sort_index=20,
                    icon="configuration",
                ),
                TopicMenuItem(
                    name="orbvis_connections",
                    title=_("Connections"),
                    url=f"{_url_prefix()}orbvis/#/admin/connections",
                    sort_index=30,
                    icon="sites",
                ),
                TopicMenuItem(
                    name="orbvis_images",
                    title=_("Images"),
                    url=f"{_url_prefix()}orbvis/#/admin/icons",
                    sort_index=40,
                    icon="icons",
                ),
            ]
        return [
            TopicMenuTopic(
                name="orbvis",
                title=_("OrbVis"),
                icon="save_dashboard",
                items=items,
            )
        ]

    try:
        mega_menu_registry.register(
            MegaMenu(
                name="orbvis",
                title=_("OrbVis"),
                icon="save_dashboard",
                sort_index=16,
                topics=_orbvis_topics_24,
            )
        )
    except Exception:
        # Already registered (plugin reloaded) — ignore.
        pass

    if not getattr(_Renderer24._get_main_menu_items, "_orbvis_patched", False):
        _orig_get_items_24 = _Renderer24._get_main_menu_items

        def _patched_get_items_24(self):  # type: ignore[no-untyped-def]
            items = _orig_get_items_24(self)
            if not _is_local_install() or not _user_may_use():
                return [item for item in items if item.name != "orbvis"]
            return [
                item._replace(icon=_SelfActive(str(item.icon))) if item.name == "orbvis" else item
                for item in items
            ]

        _patched_get_items_24._orbvis_patched = True  # type: ignore[attr-defined]
        _Renderer24._get_main_menu_items = _patched_get_items_24  # type: ignore[method-assign]

except ImportError:
    try:
        # Checkmk 2.5
        from cmk.gui.i18n import _
        from cmk.gui.main_menu import main_menu_registry
        from cmk.gui.main_menu_types import MainMenu, MainMenuItem, MainMenuTopic
        from cmk.gui.sidebar.main_menu import MainMenuRenderer as _Renderer25
        from cmk.gui.type_defs import IconNames, StaticIcon
        from cmk.gui.utils.roles import UserPermissions

        # Later 2.5 patch releases replaced MainMenu(topics=...) with
        # MainMenu(action=RenderTopics(...)); earlier ones lack RenderTopics.
        try:
            from cmk.gui.main_menu_types import RenderTopics

            _HAS_RENDER_TOPICS = True
        except ImportError:
            _HAS_RENDER_TOPICS = False

        def _orbvis_topics_25(user_permissions: UserPermissions) -> list:
            if not _is_local_install() or not _user_may_use():
                return []
            entries = [
                MainMenuItem(
                    name="orbvis_boards",
                    title=_("Boards"),
                    url=f"{_url_prefix()}orbvis/",
                    sort_index=10,
                    icon=StaticIcon(IconNames.save_dashboard),
                ),
            ]
            if _user_may_configure():
                entries += [
                    MainMenuItem(
                        name="orbvis_settings",
                        title=_("Settings"),
                        url=f"{_url_prefix()}orbvis/#/admin/settings",
                        sort_index=20,
                        icon=StaticIcon(IconNames.configuration),
                    ),
                    MainMenuItem(
                        name="orbvis_connections",
                        title=_("Connections"),
                        url=f"{_url_prefix()}orbvis/#/admin/connections",
                        sort_index=30,
                        icon=StaticIcon(IconNames.sites),
                    ),
                    MainMenuItem(
                        name="orbvis_images",
                        title=_("Images"),
                        url=f"{_url_prefix()}orbvis/#/admin/icons",
                        sort_index=40,
                        icon=StaticIcon(IconNames.icons),
                    ),
                    MainMenuItem(
                        name="orbvis_api_docs",
                        title=_("API documentation"),
                        url=f"{_url_prefix()}orbvis/api/docs",
                        target="_blank",
                        sort_index=50,
                        icon=StaticIcon(IconNames.api),
                    ),
                ]
            return [
                MainMenuTopic(
                    name="orbvis",
                    title=_("OrbVis"),
                    icon=StaticIcon(IconNames.save_dashboard),
                    entries=entries,
                )
            ]

        _menu_kwargs: dict[str, object] = (
            {"action": RenderTopics(topics=_orbvis_topics_25)}
            if _HAS_RENDER_TOPICS
            else {"topics": _orbvis_topics_25}
        )

        try:
            main_menu_registry.register(
                MainMenu(
                    name="orbvis",
                    title=_("OrbVis"),
                    icon=StaticIcon(IconNames.save_dashboard),
                    sort_index=16,
                    **_menu_kwargs,
                )
            )
        except Exception:
            pass

        if not getattr(_Renderer25._show_main_menu_content, "_orbvis_patched", False):
            _orig_show_25 = _Renderer25._show_main_menu_content

            def _patched_show_25(
                self, user_permissions: UserPermissions, popup_triggers: list
            ) -> None:  # type: ignore[no-untyped-def]
                if _is_local_install() and _user_may_use():
                    popup_triggers = [
                        pt._replace(icon=_SelfActive(str(pt.icon))) if pt.name == "orbvis" else pt
                        for pt in popup_triggers
                    ]
                else:
                    popup_triggers = [pt for pt in popup_triggers if pt.name != "orbvis"]
                _orig_show_25(self, user_permissions, popup_triggers)

            _patched_show_25._orbvis_patched = True  # type: ignore[attr-defined]
            _Renderer25._show_main_menu_content = _patched_show_25  # type: ignore[method-assign]

    except ImportError:
        try:
            # Checkmk 2.6+
            from cmk.gui.i18n import _, _l
            from cmk.gui.main_menu import main_menu_registry
            from cmk.gui.main_menu_types import MainMenuItem
            from cmk.gui.utils.roles import UserPermissions
            from cmk.shared_typing.main_menu import (
                NavItemIdEnum,
                NavItemShortcut,
                NavItemTopic,
                NavItemTopicEntry,
            )

            # NavItemIdEnum is a closed str-Enum; extend it at runtime so that
            # NavItemIdEnum("orbvis") succeeds inside _get_nav_item_from_main_menu_item.
            _id = "orbvis"
            _member = str.__new__(NavItemIdEnum, _id)
            _member._name_ = _id  # type: ignore[attr-defined]
            _member._value_ = _id  # type: ignore[attr-defined]
            NavItemIdEnum._value2member_map_[_id] = _member  # type: ignore[attr-defined]
            NavItemIdEnum._member_map_[_id] = _member  # type: ignore[attr-defined]
            NavItemIdEnum._member_names_.append(_id)  # type: ignore[attr-defined]
            type.__setattr__(NavItemIdEnum, _id, _member)

            def _orbvis_topics_26(user_permissions: UserPermissions) -> list:
                if not _is_local_install() or not _user_may_use():
                    return []
                entries = [
                    NavItemTopicEntry(
                        id="orbvis_boards",
                        title=_("Boards"),
                        url=f"{_url_prefix()}orbvis/",
                        target="main",
                        sort_index=10,
                    ),
                ]
                if _user_may_configure():
                    entries += [
                        NavItemTopicEntry(
                            id="orbvis_settings",
                            title=_("Settings"),
                            url=f"{_url_prefix()}orbvis/#/admin/settings",
                            target="main",
                            sort_index=20,
                        ),
                        NavItemTopicEntry(
                            id="orbvis_connections",
                            title=_("Connections"),
                            url=f"{_url_prefix()}orbvis/#/admin/connections",
                            target="main",
                            sort_index=30,
                        ),
                        NavItemTopicEntry(
                            id="orbvis_images",
                            title=_("Images"),
                            url=f"{_url_prefix()}orbvis/#/admin/icons",
                            target="main",
                            sort_index=40,
                        ),
                        NavItemTopicEntry(
                            id="orbvis_api_docs",
                            title=_("API documentation"),
                            url=f"{_url_prefix()}orbvis/api/docs",
                            target="_blank",
                            sort_index=50,
                        ),
                    ]
                return [
                    NavItemTopic(
                        id="orbvis",
                        title=_("OrbVis"),
                        sort_index=10,
                        entries=entries,
                    )
                ]

            # Pass the hint wherever MainMenuItem has the field; newer builds require it.
            _hint_kwargs: dict[str, object] = (
                {"hint": _l("Boards of hosts, services and their states")}
                if "hint" in getattr(MainMenuItem, "__dataclass_fields__", {})
                else {}
            )
            try:
                main_menu_registry.register(
                    MainMenuItem(
                        id=NavItemIdEnum(_id),
                        title=_("OrbVis"),
                        sort_index=16,
                        shortcut=NavItemShortcut(key="o", alt=True),
                        get_topics=_orbvis_topics_26,
                        **_hint_kwargs,
                    )
                )
            except Exception:
                pass

        except ImportError:
            pass
