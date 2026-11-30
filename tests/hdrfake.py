"""pyadcp's FakeProjector, extended with the VW295ES's HDR behaviour seen on 2026-11-29:
gamma_correction and xvcolor answer err_inactive while HDR is processed, and color_space
reads bt2020. `signal` is the same for SDR and HDR.

For preset tests it can also ignore sets of some commands (answer ok, change nothing),
run hooks after a set, and model the per-picture-mode storage of a setting."""

from fake_projector import FakeProjector


class HdrFake(FakeProjector):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hdr = False
        self.signal = "3840x2160/60p"
        self.hdr_color_space = "bt2020"
        self.ignore_sets: set[str] = set()
        self.after_set: list = []  # fn(name, line)
        self.per_mode: set[str] = set()  # settings stored per picture mode
        self._mode_store: dict[tuple[str, str], object] = {}

    def _reply(self, line: str) -> str:
        if line in self.reply_overrides:
            return self.reply_overrides[line]
        name = line.split(" ")[0]
        on = self.power_status == "on"
        if on and name == "signal" and line.endswith(" ?"):
            return '"' + self.signal + '"'
        if on and self.hdr and name in ("gamma_correction", "xvcolor"):
            return "err_inactive"
        if on and self.hdr and line == "color_space ?":
            return '"' + self.hdr_color_space + '"'
        is_set = on and " ?" not in line and name != "key" and " " in line
        if is_set and name in self.ignore_sets:
            return "ok"
        before_mode = self.state.get("picture_mode")
        reply = super()._reply(line)
        if is_set and reply == "ok":
            if name == "picture_mode" and self.state["picture_mode"] != before_mode:
                for setting in self.per_mode:
                    self._mode_store[(before_mode, setting)] = self.state[setting]
                    default = self._default_for(self.model.commands[setting], None)
                    self.state[setting] = self._mode_store.get((self.state["picture_mode"], setting), default)
            for hook in self.after_set:
                hook(name, line)
        return reply

    def sets(self, command: str) -> list[str]:
        return [line for line in self.received if line.startswith(command + " ") and " ?" not in line]
