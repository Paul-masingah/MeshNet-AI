"""
MeshNet-AI — ui.py
==================
Native GUI layer — KivyMD split-screen dashboard.

Layout
------
MeshNetRootWidget (MDBoxLayout — horizontal)
├── LeftPanel  (MDCard — system monitor)
│   ├── StatusBar          — BT / Wi-Fi indicators + scenario selector
│   ├── PeerListView       — scrollable active-peer list
│   ├── HopLogView         — real-time hop-by-hop broadcast log
│   └── BroadcastSOSButton — prominent action button
└── RightPanel (MDCard — map + controls)
    ├── MapView            — offline tile map (kivy_garden.mapview)
    └── MapToolbar         — satellite toggle + centre-path button

All inter-module wiring happens here; no business logic lives in this file.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from kivy.clock import Clock
from kivy.properties import (
    BooleanProperty, StringProperty, ListProperty, ObjectProperty,
)
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.utils import platform


from kivymd.app import MDApp
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.button import MDRaisedButton, MDFlatButton, MDIconButton
from kivymd.uix.card import MDCard
from kivymd.uix.dialog import MDDialog
from kivymd.uix.label import MDLabel
from kivymd.uix.list import (
    MDList, TwoLineIconListItem, IconLeftWidget,
)
from kivymd.uix.selectioncontrol import MDSwitch
from kivymd.uix.snackbar import Snackbar
from kivymd.uix.toolbar import MDTopAppBar

# Local modules
from routing   import RoutingEngine, MeshNode, mock_topology
from messaging import BroadcastEngine, HandshakeLogger, SOSPacket
from mapview_module import MapManager

logger = logging.getLogger(__name__)

# ── Scenario configuration ────────────────────────────────────────────────────

SCENARIOS: dict[str, dict] = {
    "Flood": {
        "icon"                 : "water",
        "battery_threshold_warn": 30,
        "max_hops"             : 8,
        "priority_node_types"  : ["gateway", "relay"],
        "description"          : "Elevated terrain nodes preferred. "
                                 "Max 8 hops. Battery warn at 30 %.",
    },
    "Earthquake": {
        "icon"                 : "image-broken-variant",
        "battery_threshold_warn": 25,
        "max_hops"             : 10,
        "priority_node_types"  : ["gateway", "relay", "smartphone"],
        "description"          : "Wide coverage. Max 10 hops. "
                                 "Battery warn at 25 %.",
    },
    "War Zone": {
        "icon"                 : "shield-alert",
        "battery_threshold_warn": 40,
        "max_hops"             : 5,
        "priority_node_types"  : ["gateway"],
        "description"          : "Minimal footprint. Max 5 hops. "
                                 "Battery warn at 40 %. Encryption enforced.",
    },
}

SCENARIO_NAMES = list(SCENARIOS.keys())


# ── Peer list item ────────────────────────────────────────────────────────────

class PeerListItem(TwoLineIconListItem):
    """
    Single row in the peer list.

    Parameters
    ----------
    node  : MeshNode
    score : float routing score
    """

    def __init__(self, node: MeshNode, score: float, **kwargs):
        bat_str    = f"{node.battery_level:.0f}%"
        # Colorize battery level based on threshold
        if node.battery_level < 30:
            bat_display = f"[color=ff4444]🪫 {bat_str}[/color]"
        elif node.battery_level < 60:
            bat_display = f"[color=ffaa00]🔋 {bat_str}[/color]"
        else:
            bat_display = f"[color=26d973]🔋 {bat_str}[/color]"

        hq_flag    = " [color=ffaa00][b]🛰 HQ[/b][/color]" if node.has_weather_hq_signal else ""
        score_str  = f"Score: [b]{score:.3f}[/b]{hq_flag}"

        super().__init__(
            text       = f"[b]{node.node_id}[/b]  ([color=3399ff]{node.device_type.upper()}[/color])  {bat_display}",
            secondary_text = score_str,
            theme_text_color = "Custom",
            text_color = (0.9, 0.95, 1, 1),
            secondary_theme_text_color = "Custom",
            secondary_text_color = (0.7, 0.75, 0.8, 1),
            **kwargs,
        )
        icon_name = "access-point-check" if node.is_active else "access-point-remove"
        icon_widget = IconLeftWidget(icon=icon_name)
        if node.is_active:
            icon_widget.theme_text_color = "Custom"
            icon_widget.text_color = (0.15, 0.85, 0.4, 1.0) # Cyber Green
        else:
            icon_widget.theme_text_color = "Custom"
            icon_widget.text_color = (0.85, 0.15, 0.15, 1.0) # Cyber Red
        self.add_widget(icon_widget)


# ── Hop log panel ─────────────────────────────────────────────────────────────

class HopLogView(ScrollView):
    """
    Scrollable text log of hop-by-hop broadcast events.
    Updated from the main thread via append_log().
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._list = MDList()
        self.add_widget(self._list)
        self._count = 0

    def append_log(self, text: str) -> None:
        self._count += 1
        label = MDLabel(
            text         = f"[color=3399ff][b][{self._count:03d}][/b][/color]  {text}",
            font_style   = "Caption",
            theme_text_color = "Custom",
            text_color   = (0.85, 0.9, 0.95, 1),
            size_hint_y  = None,
            height       = 28,
            markup       = True,
        )
        self._list.add_widget(label)
        # Auto-scroll to bottom
        Clock.schedule_once(
            lambda dt: setattr(self, "scroll_y", 0), 0.05
        )

    def clear_log(self) -> None:
        self._list.clear_widgets()
        self._count = 0


# ── Backend manual configuration and retry card ───────────────────────────────

class BackendConnectionCard(MDCard):
    """
    A card that shows manual backend configuration and connection retry options.
    Styled with a dark background, blue border, retry button, text input for
    custom IP configuration, and a connect button.
    """

    def __init__(self, connect_callback=None, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "vertical"
        self.padding = "12dp"
        self.spacing = "8dp"
        self.radius = [12, 12, 12, 12]
        self.size_hint_y = None
        self.height = "165dp"
        self.elevation = 4

        # Deep obsidian background and subtle cyan/blue border
        self.md_bg_color = (0.05, 0.07, 0.12, 1)
        self.line_color = (0.12, 0.45, 0.9, 0.4)
        self.line_width = 1.2

        self._connect_cb = connect_callback

        # ── Title Row ────────────────────────────────────────────────────────
        title_row = MDBoxLayout(
            orientation="horizontal",
            size_hint_y=None,
            height="36dp",
            spacing="8dp"
        )
        # Wifi symbol using standard text representation
        wifi_icon = MDLabel(
            text="[color=1a8cff]🛜[/color]",
            size_hint_x=None,
            width="28dp",
            font_style="Subtitle1",
            markup=True
        )
        title_label = MDLabel(
            text="[b]No MeshNet Found[/b]",
            font_style="Subtitle1",
            theme_text_color="Custom",
            text_color=(0.9, 0.95, 1, 1),
            markup=True
        )
        self.retry_button = MDRaisedButton(
            text="Retry",
            font_style="Caption",
            size_hint_x=None,
            width="64dp",
            size_hint_y=None,
            height="32dp",
            md_bg_color=(0.12, 0.45, 0.9, 1),
            on_release=self._on_retry_pressed
        )
        title_row.add_widget(wifi_icon)
        title_row.add_widget(title_label)
        title_row.add_widget(self.retry_button)
        self.add_widget(title_row)

        # ── Description ──────────────────────────────────────────────────────
        self.desc_label = MDLabel(
            text="No MeshNet backend found. Configure manually or ensure backend is running on the same network.",
            theme_text_color="Secondary",
            font_style="Caption",
            size_hint_y=None,
            height="34dp"
        )
        self.add_widget(self.desc_label)

        # ── Input Row ────────────────────────────────────────────────────────
        input_row = MDBoxLayout(
            orientation="horizontal",
            size_hint_y=None,
            height="40dp",
            spacing="8dp"
        )
        self.url_input = TextInput(
            text="http://192.168.x.x:4000",
            hint_text="http://192.168.x.x:4000",
            multiline=False,
            background_color=(0.03, 0.04, 0.08, 1),
            foreground_color=(0.9, 0.95, 1, 1),
            cursor_color=(0.12, 0.45, 0.9, 1),
            padding=[8, 10, 8, 8],
            font_size="13sp",
            size_hint_x=0.75
        )
        self.connect_button = MDRaisedButton(
            text="Connect",
            font_style="Button",
            size_hint_x=0.25,
            size_hint_y=None,
            height="36dp",
            md_bg_color=(0.2, 0.25, 0.35, 1),
            on_release=self._on_connect_pressed
        )
        input_row.add_widget(self.url_input)
        input_row.add_widget(self.connect_button)
        self.add_widget(input_row)

    def set_connect_callback(self, cb) -> None:
        self._connect_cb = cb

    def set_loading(self, loading: bool) -> None:
        """Disable or enable components during connecting state."""
        self.retry_button.disabled = loading
        self.connect_button.disabled = loading
        self.url_input.disabled = loading
        if loading:
            self.connect_button.text = "..."
            self.retry_button.text = "..."
        else:
            self.connect_button.text = "Connect"
            self.retry_button.text = "Retry"

    def _on_retry_pressed(self, *_) -> None:
        if self._connect_cb:
            self._connect_cb(self.url_input.text, is_retry=True)

    def _on_connect_pressed(self, *_) -> None:
        if self._connect_cb:
            self._connect_cb(self.url_input.text, is_retry=False)


# ── Custom Slate Divider ──────────────────────────────────────────────────────

def CustomDivider():
    return MDBoxLayout(
        size_hint_y=None,
        height="1.2dp",
        md_bg_color=(0.12, 0.16, 0.25, 0.4), # Slate divider line
    )


# ── Left panel ────────────────────────────────────────────────────────────────

class LeftPanel(MDCard):
    """
    System monitor panel (left half of dashboard).
    Contains: status bar, peer list, hop log, SOS button.
    """

    current_scenario = StringProperty(SCENARIO_NAMES[0])

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation  = "vertical"
        self.padding      = "12dp"
        self.spacing      = "8dp"
        self.elevation    = 4
        self.radius       = [12, 12, 12, 12]

        # ── Header ───────────────────────────────────────────────────────────
        self._header = MDTopAppBar(
            title          = "📡  MeshNet Monitor",
            size_hint_y    = None,
            height         = "50dp",
            elevation      = 0,
            md_bg_color    = (0.08, 0.11, 0.18, 1),
            specific_text_color = (0.9, 0.95, 1, 1),
        )
        self.add_widget(self._header)

        # ── Backend Connection Banner Container ───────────────────────────────
        self._backend_container = MDBoxLayout(
            orientation="vertical",
            size_hint_y=None,
            height="165dp"
        )
        self._backend_card = BackendConnectionCard()
        self._backend_container.add_widget(self._backend_card)
        self.add_widget(self._backend_container)

        self.add_widget(CustomDivider())

        # ── Status indicators row ─────────────────────────────────────────────
        self._status_row = MDBoxLayout(
            orientation = "horizontal",
            size_hint_y = None,
            height      = "40dp",
            spacing     = "16dp",
        )
        self._bt_label   = MDLabel(
            text             = "BT: --",
            theme_text_color = "Custom",
            text_color       = (0.9, 0.95, 1, 1),
            font_style       = "Caption",
            markup           = True,
        )
        self._wifi_label = MDLabel(
            text             = "WiFi: --",
            theme_text_color = "Custom",
            text_color       = (0.9, 0.95, 1, 1),
            font_style       = "Caption",
            markup           = True,
        )
        self._log_label = MDLabel(
            text             = "Logs: 0",
            theme_text_color = "Custom",
            text_color       = (0.9, 0.95, 1, 1),
            font_style       = "Caption",
            markup           = True,
        )
        self._backend_label = MDLabel(
            text             = "Backend: OFFLINE",
            theme_text_color = "Custom",
            text_color       = (0.9, 0.95, 1, 1),
            font_style       = "Caption",
            markup           = True,
        )
        self._status_row.add_widget(self._bt_label)
        self._status_row.add_widget(self._wifi_label)
        self._status_row.add_widget(self._log_label)
        self._status_row.add_widget(self._backend_label)
        self.add_widget(self._status_row)

        self.add_widget(CustomDivider())

        # ── Scenario selector row ─────────────────────────────────────────────
        scenario_row = MDBoxLayout(
            orientation = "horizontal",
            size_hint_y = None,
            height      = "48dp",
            spacing     = "8dp",
        )
        self._scenario_label = MDLabel(
            text      = "[b]Scenario:[/b]",
            size_hint_x = 0.30,
            font_style= "Subtitle2",
            theme_text_color = "Custom",
            text_color = (0.9, 0.95, 1, 1),
            markup    = True,
        )
        scenario_row.add_widget(self._scenario_label)

        self._scenario_buttons = {}
        for name in SCENARIO_NAMES:
            btn = MDRaisedButton(
                text        = name,
                size_hint_x = 0.23,
                font_style  = "Caption",
                on_release  = lambda x, n=name: self.set_scenario(n),
            )
            scenario_row.add_widget(btn)
            self._scenario_buttons[name] = btn
        self.add_widget(scenario_row)

        # ── Scenario description label ────────────────────────────────────────
        self._scenario_desc = MDLabel(
            text             = SCENARIOS[self.current_scenario]["description"],
            theme_text_color = "Hint",
            font_style       = "Caption",
            size_hint_y      = None,
            height           = "36dp",
        )
        self.add_widget(self._scenario_desc)

        self.add_widget(CustomDivider())

        # ── Section: Active peers ─────────────────────────────────────────────
        self.add_widget(MDLabel(
            text       = "👥 [b]Active Peers[/b]",
            font_style = "Subtitle2",
            size_hint_y= None,
            height     = "32dp",
            markup     = True,
            theme_text_color = "Custom",
            text_color = (0.12, 0.45, 0.9, 1),
        ))
        self._peer_scroll = ScrollView(size_hint_y=0.35)
        self._peer_list   = MDList()
        self._peer_scroll.add_widget(self._peer_list)
        self.add_widget(self._peer_scroll)

        self.add_widget(CustomDivider())

        # ── Section: Broadcast log ────────────────────────────────────────────
        self.add_widget(MDLabel(
            text       = "📶 [b]Broadcast Log[/b]",
            font_style = "Subtitle2",
            size_hint_y= None,
            height     = "32dp",
            markup     = True,
            theme_text_color = "Custom",
            text_color = (0.12, 0.45, 0.9, 1),
        ))
        self._hop_log = HopLogView(size_hint_y=0.30)
        self.add_widget(self._hop_log)

        self.add_widget(CustomDivider())

        # ── SOS broadcast button ──────────────────────────────────────────────
        self._sos_button = MDRaisedButton(
            text        = "  📡  BROADCAST SOS  ",
            font_style  = "H6",
            md_bg_color = (0.85, 0.15, 0.15, 1),
            size_hint_y = None,
            height      = "64dp",
            on_release  = self._on_sos_pressed,
        )
        self.add_widget(self._sos_button)

        # Initialize scenario buttons highlighting
        self.set_scenario(self.current_scenario)

        # ── Internal state ────────────────────────────────────────────────────
        self._broadcasting = False
        self._broadcast_cb = None   # injected by MeshNetRootWidget

    # ── Public API ────────────────────────────────────────────────────────────

    def show_backend_card(self, show: bool) -> None:
        """Dynamically collapse or expand the backend card space."""
        if show:
            self._backend_container.height = "165dp"
            self._backend_container.opacity = 1
            self._backend_card.disabled = False
        else:
            self._backend_container.height = "0dp"
            self._backend_container.opacity = 0
            self._backend_card.disabled = True

    def set_backend_status(self, connected: bool, url: str = "") -> None:
        if connected:
            self._backend_label.text = "🌐 [b]Backend[/b]: [color=26d973]ONLINE[/color]"
        else:
            self._backend_label.text = "🌐 [b]Backend[/b]: [color=ff4444]OFFLINE[/color]"

    def set_hardware_state(self, bt_state: str, wifi_state: str) -> None:
        # Bluetooth formatting
        if bt_state in ("ON", "STUB_ON"):
            bt_text = "🔵 [b]BT[/b]: [color=3399ff]ON[/color]"
        elif bt_state in ("TURNING_ON", "TURNING_OFF"):
            bt_text = "⏳ [b]BT[/b]: [color=ffaa00]WAIT[/color]"
        else:
            bt_text = "⚪ [b]BT[/b]: [color=888888]OFF[/color]"

        # Wi-Fi formatting
        if wifi_state in ("ENABLED", "STUB_ON"):
            wifi_text = "📶 [b]WiFi[/b]: [color=26d973]ON[/color]"
        elif wifi_state in ("ENABLING", "DISABLING"):
            wifi_text = "⏳ [b]WiFi[/b]: [color=ffaa00]WAIT[/color]"
        else:
            wifi_text = "⚪ [b]WiFi[/b]: [color=888888]OFF[/color]"

        self._bt_label.text = bt_text
        self._wifi_label.text = wifi_text

    def set_log_count(self, count: int) -> None:
        self._log_label.text = f"📁 [b]Logs[/b]: [color=ffaa00]{count}[/color]"

    def set_scenario(self, name: str) -> None:
        self.current_scenario       = name
        self._scenario_desc.text    = SCENARIOS[name]["description"]
        self._scenario_label.text   = f"Scenario: {name}"
        logger.info("[UI] Scenario set to: %s", name)

        # Update button styles dynamically
        for n, btn in self._scenario_buttons.items():
            if n == name:
                # Active styling with distinct scenario colors
                if n == "Flood":
                    btn.md_bg_color = (0.12, 0.45, 0.9, 1)      # Cyber Blue
                    btn.text_color = (1, 1, 1, 1)
                elif n == "Earthquake":
                    btn.md_bg_color = (0.9, 0.55, 0.1, 1)      # Cyber Orange
                    btn.text_color = (1, 1, 1, 1)
                elif n == "War Zone":
                    btn.md_bg_color = (0.85, 0.15, 0.15, 1)    # Cyber Red
                    btn.text_color = (1, 1, 1, 1)
            else:
                # Inactive styling - subtle and blends with card background
                btn.md_bg_color = (0.12, 0.16, 0.25, 0.6)
                btn.text_color = (0.6, 0.65, 0.75, 1)

    def populate_peers(self, nodes: list[MeshNode]) -> None:
        """Refresh the peer list with routing-scored nodes."""
        self._peer_list.clear_widgets()
        for node in nodes:
            item = PeerListItem(node=node, score=node.routing_score)
            self._peer_list.add_widget(item)

    def log_hop(self, hop_idx: int, node_id: str, status: str) -> None:
        if status == "TX":
            arrow = "[color=1a8cff]→[/color]"
            status_display = "[color=1a8cff][b]TX[/b][/color]"
        else:
            arrow = "[color=26d973]✔[/color]"
            status_display = "[color=26d973][b]RX[/b][/color]"

        text  = f"Hop [b]{hop_idx + 1:02d}[/b] {arrow} [b]{node_id}[/b]  [{status_display}]"
        self._hop_log.append_log(text)

    def set_broadcast_callback(self, cb) -> None:
        self._broadcast_cb = cb

    def set_broadcasting(self, active: bool) -> None:
        self._broadcasting = active
        self._sos_button.disabled = active
        if active:
            self._sos_button.text = "  ⏳  Broadcasting…  "
            self._sos_button.md_bg_color = (0.3, 0.3, 0.35, 1)
        else:
            self._sos_button.text = "  📡  BROADCAST SOS  "
            self._sos_button.md_bg_color = (0.85, 0.15, 0.15, 1)

    # ── Internal handlers ─────────────────────────────────────────────────────

    def _on_sos_pressed(self, *_) -> None:
        if self._broadcasting:
            return
        if self._broadcast_cb:
            self._broadcast_cb(self.current_scenario)


# ── Right panel ───────────────────────────────────────────────────────────────

class RightPanel(MDCard):
    """
    Offline map panel (right half of dashboard).
    Hosts MapView and the satellite toggle toolbar.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "vertical"
        self.padding     = "8dp"
        self.spacing     = "6dp"
        self.elevation   = 4
        self.radius      = [12, 12, 12, 12]

        # ── Map toolbar ───────────────────────────────────────────────────────
        toolbar = MDBoxLayout(
            orientation = "horizontal",
            size_hint_y = None,
            height      = "48dp",
            spacing     = "12dp",
            padding     = ["8dp", "0dp"],
        )
        toolbar.add_widget(MDLabel(
            text       = "🗺️  [b]Offline Map[/b]",
            font_style = "Subtitle2",
            theme_text_color = "Custom",
            text_color = (0.12, 0.45, 0.9, 1),
            size_hint_x= 0.5,
            markup     = True,
        ))

        # Satellite toggle
        self._sat_label = MDLabel(
            text        = "Satellite",
            font_style  = "Caption",
            theme_text_color = "Custom",
            text_color = (0.9, 0.95, 1, 1),
            size_hint_x = None,
            width       = "70dp",
        )
        self._sat_switch = MDSwitch(
            size_hint_x = None,
            width       = "56dp",
        )
        self._sat_switch.bind(active=self._on_satellite_toggle)

        # Centre-path button
        self._centre_btn = MDIconButton(
            icon       = "crosshairs-gps",
            theme_text_color = "Custom",
            text_color = (0.12, 0.45, 0.9, 1),
            on_release = self._on_centre_pressed,
        )

        toolbar.add_widget(self._sat_label)
        toolbar.add_widget(self._sat_switch)
        toolbar.add_widget(self._centre_btn)
        self.add_widget(toolbar)

        # ── Map widget ────────────────────────────────────────────────────────
        try:
            from kivy_garden.mapview import MapView as _MapView  # type: ignore
            self._map_view = _MapView(
                lat        = 34.0522,
                lon        = -118.2437,
                zoom       = 13,
                size_hint  = (1, 1),
            )
        except ImportError:
            # Beautiful fallback placeholder layout when mapview garden package is absent
            fallback = MDBoxLayout(
                orientation="vertical",
                padding="24dp",
                spacing="12dp",
                md_bg_color=(0.05, 0.07, 0.12, 1),
                radius=[8, 8, 8, 8],
            )
            fallback.add_widget(MDLabel(
                text="[color=ff9800][size=48dp]🗺️[/size][/color]\n\n"
                     "[b][size=18sp]Offline Map Simulation[/size][/b]\n\n"
                     "[size=13sp][color=a0aec0]kivy_garden.mapview is not active on this environment.[/color]\n"
                     "[color=a0aec0]Standard offline tile routing path will be dynamically rendered on deployment.[/color][/size]",
                halign="center",
                markup=True,
                theme_text_color="Custom",
                text_color=(0.9, 0.95, 1, 1),
            ))
            self._map_view = fallback

        self.add_widget(self._map_view)

        # ── Internal state ────────────────────────────────────────────────────
        self._map_mgr   : Optional[MapManager] = None
        self._sat_toggle_cb  = None
        self._centre_cb      = None

    # ── Public API ────────────────────────────────────────────────────────────

    def init_map_manager(self) -> None:
        self._map_mgr = MapManager(self._map_view)

    def set_satellite_callback(self, cb) -> None:
        self._sat_toggle_cb = cb

    def set_centre_callback(self, cb) -> None:
        self._centre_cb = cb

    @property
    def map_manager(self) -> Optional[MapManager]:
        return self._map_mgr

    # ── Handlers ──────────────────────────────────────────────────────────────

    def _on_satellite_toggle(self, switch, value: bool) -> None:
        if self._map_mgr:
            self._map_mgr.toggle_satellite(value)
        if self._sat_toggle_cb:
            self._sat_toggle_cb(value)
        mode_str = "Satellite 🛰" if value else "Standard 🗺"
        Snackbar(text=f"Map mode: {mode_str}", duration=1.5).open()

    def _on_centre_pressed(self, *_) -> None:
        if self._centre_cb:
            self._centre_cb()


# ── Root widget ───────────────────────────────────────────────────────────────

class MeshNetRootWidget(MDBoxLayout):
    """
    Top-level widget.  Wires all sub-components together and owns the
    RoutingEngine, BroadcastEngine, and HandshakeLogger instances.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = "horizontal"
        self.spacing     = "8dp"
        self.padding     = "8dp"

        # ── Backend Connectivity State ────────────────────────────────────────
        self.backend_connected = False
        self.backend_url = "http://127.0.0.1:4000"  # default local backend
        self._backend_nodes = []

        # ── Engine instances ──────────────────────────────────────────────────
        self._routing_engine  = RoutingEngine()
        self._hs_logger       = HandshakeLogger()
        self._broadcast_engine= BroadcastEngine(self._hs_logger)

        # ── Panel widgets ─────────────────────────────────────────────────────
        self._left  = LeftPanel(size_hint_x=0.38)
        self._right = RightPanel(size_hint_x=0.62)
        self.add_widget(self._left)
        self.add_widget(self._right)

        # ── Wire callbacks ────────────────────────────────────────────────────
        self._left.set_broadcast_callback(self._on_broadcast_sos)
        self._right.set_satellite_callback(self._on_sat_toggle)
        self._right.set_centre_callback(self._on_centre_path)
        self._left._backend_card.set_connect_callback(self.check_backend_connection)

        # ── State ─────────────────────────────────────────────────────────────
        self._current_result = None
        self._nodes          = []

        # ── Deferred init (map must be added to the window first) ─────────────
        Clock.schedule_once(self._post_init, 0.2)

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def _post_init(self, dt) -> None:
        """Called one frame after the widget tree is ready."""
        self._right.init_map_manager()

        # Initial check to see if backend is running on start
        self.check_backend_connection(self.backend_url)

        self._refresh_topology()
        # Poll hardware state every 5 s and update status bar
        Clock.schedule_interval(self._poll_hardware, 5.0)
        # Refresh log count every 10 s
        Clock.schedule_interval(self._refresh_log_count, 10.0)
        # Periodically poll backend if connected
        Clock.schedule_interval(self._poll_backend_topology, 8.0)

        self._refresh_log_count(0)
        logger.info("[UI] MeshNetRootWidget initialised.")

    def shutdown(self) -> None:
        """Called by MeshNetApp.on_stop()."""
        self._broadcast_engine.abort()

    # ── Backend connection checking & polling ─────────────────────────────────

    def check_backend_connection(self, url: str, is_retry: bool = False) -> None:
        """Trigger connection check to backend in a background thread."""
        self._left._backend_card.set_loading(True)
        threading.Thread(target=self._async_check, args=(url,), daemon=True).start()

    def _async_check(self, url: str) -> None:
        import urllib.request
        import json

        # Clean URL (e.g. remove trailing slash)
        url = url.strip().rstrip('/')
        if not url.startswith("http://") and not url.startswith("https://"):
            url = "http://" + url

        success = False
        nodes_fetched = []
        try:
            req_url = f"{url}/api/mesh/topology"
            logger.info("[BACKEND] Querying %s", req_url)

            req = urllib.request.Request(
                req_url,
                headers={'User-Agent': 'MeshNet-AI-App'}
            )
            with urllib.request.urlopen(req, timeout=4.0) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode('utf-8'))
                    nodes_data = data.get("nodes")
                    if isinstance(nodes_data, list):
                        nodes_fetched = nodes_data
                        success = True
                    else:
                        # Fallback if topology endpoint succeeds but is non-standard
                        success = True
        except Exception as exc:
            logger.warning("[BACKEND] Failed connection to %s: %s", url, exc)

        # Schedule UI update on Kivy's main thread
        Clock.schedule_once(lambda dt: self._on_connection_checked(success, url, nodes_fetched), 0)

    def _on_connection_checked(self, success: bool, url: str, nodes_data: list) -> None:
        self._left._backend_card.set_loading(False)
        if success:
            self.backend_connected = True
            self.backend_url = url
            self._left.show_backend_card(False)
            self._left.set_backend_status(True, url)

            # Convert JSON nodes to MeshNode objects
            parsed_nodes = []
            for n_dict in nodes_data:
                parsed_nodes.append(self._parse_backend_node(n_dict))

            # Save fetched nodes
            self._backend_nodes = parsed_nodes

            # Force topology refresh
            self._refresh_topology()
            Snackbar(text="⚡ Connected to MeshNet Backend!", duration=2).open()
        else:
            self.backend_connected = False
            self._left.show_backend_card(True)
            self._left.set_backend_status(False)
            Snackbar(text="⚠  Failed to fetch", duration=2.5).open()

    def _poll_backend_topology(self, dt) -> None:
        if self.backend_connected:
            threading.Thread(
                target=self._async_poll,
                args=(self.backend_url,),
                daemon=True
            ).start()

    def _async_poll(self, url: str) -> None:
        import urllib.request
        import json

        success = False
        nodes_fetched = []
        try:
            req_url = f"{url}/api/mesh/topology"
            req = urllib.request.Request(req_url, headers={'User-Agent': 'MeshNet-AI-App'})
            with urllib.request.urlopen(req, timeout=3.0) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode('utf-8'))
                    nodes_data = data.get("nodes")
                    if isinstance(nodes_data, list):
                        nodes_fetched = nodes_data
                        success = True
        except Exception:
            pass

        if success:
            Clock.schedule_once(lambda dt: self._on_poll_success(nodes_fetched), 0)
        else:
            Clock.schedule_once(lambda dt: self._on_poll_failure(), 0)

    def _on_poll_success(self, nodes_data: list) -> None:
        parsed_nodes = []
        for n_dict in nodes_data:
            parsed_nodes.append(self._parse_backend_node(n_dict))
        self._backend_nodes = parsed_nodes
        self._refresh_topology()

    def _on_poll_failure(self) -> None:
        if self.backend_connected:
            self.backend_connected = False
            self._left.show_backend_card(True)
            self._left.set_backend_status(False)
            self._refresh_topology()
            Snackbar(text="⚠  Lost connection to backend. Reverting to Offline Mode.", duration=3).open()

    def _parse_backend_node(self, data: dict) -> MeshNode:
        from routing import parse_backend_node
        return parse_backend_node(data)

    # ── Routing & peer refresh ────────────────────────────────────────────────

    def _refresh_topology(self) -> None:
        """Compute a fresh routing result and push it to all UI elements."""
        if self.backend_connected and self._backend_nodes:
            self._nodes = self._backend_nodes
        else:
            self._nodes = mock_topology()

        self._current_result = self._routing_engine.compute(self._nodes)

        # Update peer list
        self._left.populate_peers(self._current_result.stable_nodes)

        # Update map
        mgr = self._right.map_manager
        if mgr:
            mgr.update_nodes(self._current_result.stable_nodes)
            mgr.draw_path(
                self._nodes,
                self._current_result.optimal_path,
                is_hq=self._current_result.hq_anchor is not None,
            )

        logger.info(
            "[UI] Topology refreshed. %d stable nodes, %d-hop path.",
            len(self._current_result.stable_nodes),
            len(self._current_result.optimal_path),
        )

    # ── SOS broadcast ─────────────────────────────────────────────────────────

    def _on_broadcast_sos(self, scenario: str) -> None:
        """Triggered by LeftPanel SOS button — runs in main thread briefly."""
        if self._current_result is None or not self._current_result.optimal_path:
            Snackbar(text="⚠  No stable route available!", duration=2).open()
            return

        self._left.set_broadcasting(True)
        self._left._hop_log.clear_log()

        cfg     = SCENARIOS[scenario]
        max_hop = cfg["max_hops"]
        path    = self._current_result.optimal_path[:max_hop]

        packet = SOSPacket(
            scenario    = scenario,
            message     = (
                f"[{scenario.upper()}] EMERGENCY SOS — MeshNet-AI node. "
                f"Path quality: {self._current_result.path_quality:.2%}. "
                f"HQ anchor: {self._current_result.hq_anchor or 'none'}."
            ),
            origin_node = path[0] if path else "LOCAL",
            path        = path,
        )

        logger.info("[UI] SOS broadcast launched. Scenario=%s Hops=%d", scenario, len(path))

        self._broadcast_engine.broadcast(
            packet,
            on_hop      = self._on_hop_event,
            on_complete = self._on_broadcast_complete,
        )

    def _on_hop_event(self, hop_idx: int, node_id: str, status: str) -> None:
        """Runs on main thread (scheduled by BroadcastEngine)."""
        self._left.log_hop(hop_idx, node_id, status)

    def _on_broadcast_complete(self, packet: SOSPacket, success: bool) -> None:
        """Runs on main thread."""
        self._left.set_broadcasting(False)
        msg = (
            f"  SOS delivered!  Packet: {packet.packet_id}"
            if success
            else f"  Broadcast aborted.  Packet: {packet.packet_id}"
        )
        Snackbar(text=msg, duration=3).open()
        self._refresh_log_count(0)
        logger.info("[UI] Broadcast complete: success=%s", success)

    # ── Hardware polling ──────────────────────────────────────────────────────

    def _poll_hardware(self, dt) -> None:
        app = MDApp.get_running_app()
        if hasattr(app, "_hw"):
            self._left.set_hardware_state(
                app.hw.bt_state,
                app.hw.wifi_state,
            )

    # ── Map callbacks ─────────────────────────────────────────────────────────

    def _on_sat_toggle(self, enabled: bool) -> None:
        logger.info("[UI] Satellite mode: %s", enabled)

    def _on_centre_path(self) -> None:
        if self._current_result and self._right.map_manager:
            self._right.map_manager.center_on_path(
                self._nodes,
                self._current_result.optimal_path,
            )

    # ── Log count ─────────────────────────────────────────────────────────────

    def _refresh_log_count(self, dt) -> None:
        count = self._hs_logger.record_count()
        self._left.set_log_count(count)
