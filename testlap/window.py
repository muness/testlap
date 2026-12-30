"""Optional, read-only desktop view of the Testlap boot plan."""


def show(snapshot) -> bool:
    """Stay open until dismissed. Return False if no GTK display is available."""
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk, GLib, Gtk, Pango
    except (ImportError, ValueError):
        return False
    if not Gtk.init_check() or Gdk.Display.get_default() is None:
        return False

    loop = GLib.MainLoop()
    window = Gtk.Window(title="Testlap — Boot plan", default_width=660, default_height=600)
    header = Gtk.HeaderBar(show_title_buttons=False)
    close = Gtk.Button(label="Close", tooltip_text="Close (Esc or Ctrl+W)")
    close.connect("clicked", lambda button: window.close())
    header.pack_end(close)
    window.set_titlebar(header)
    window.set_focus(close)
    scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
    window.set_child(scroll)

    def label(text, scale=1, bold=False):
        widget = Gtk.Label(label=text, xalign=0, selectable=True, wrap=True,
                           wrap_mode=Pango.WrapMode.WORD_CHAR, hexpand=True)
        if bold or scale != 1:
            attrs = Pango.AttrList()
            attrs.insert(Pango.attr_scale_new(scale))
            if bold:
                attrs.insert(Pango.attr_weight_new(Pango.Weight.BOLD))
            widget.set_attributes(attrs)
        return widget

    def render(plan):
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7,
                       margin_top=22, margin_bottom=24, margin_start=26, margin_end=26)
        body.append(label(plan["current_line"], 1.55, bold=True))
        body.append(label("Kernel: " + plan["kernel"]))
        body.append(label(plan["headline"], 1.15, bold=True))
        if not plan["waiting"]:
            body.append(label("Continue with your agent", 1.15, bold=True))
            body.append(label("Your agent can run testlap resume to review this boot and guide the next step."))
            body.append(label("If testing on your own", bold=True))
        body.append(label(plan["detail"], 1.12))
        body.append(Gtk.Separator(margin_top=12, margin_bottom=8))
        body.append(label("Restart instructions", 1.15, bold=True))
        body.append(label(plan["next"]))
        if plan["command"]:
            command = label(plan["command"])
            command.add_css_class("monospace")
            body.append(command)

        for number, step in enumerate(plan["steps"], 1):
            body.append(Gtk.Separator(margin_top=10, margin_bottom=7))
            name = step["label"] or step["id"]
            title = f"{number}.  {name}"
            if step["current"]:
                title += "  ·  Current boot"
            heading = label(title, 1.15, bold=True)
            if step["current"]:
                heading.add_css_class("accent")
            body.append(heading)
            fields = [step["state"], step["mode"]]
            if step["id"] != name:
                fields.append(step["id"])
            body.append(label("  ·  ".join(filter(None, fields)), 0.94))
            if step["phase"] == "planned" and step["id"] != plan["to_arm"] and step["boot_setup"]:
                body.append(label("Before arming: " + step["boot_setup"]))
            if step["task"] and (not step["current"] or plan["waiting"]):
                body.append(label(step["task"]))
        scroll.set_child(body)
        scroll.get_vadjustment().set_value(0)

    def key_pressed(controller, key, code, modifiers):
        if key == Gdk.KEY_Escape or (key == Gdk.KEY_w and modifiers & Gdk.ModifierType.CONTROL_MASK):
            window.close()
            return True
        return False

    keys = Gtk.EventControllerKey()
    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", key_pressed)
    window.add_controller(keys)
    window.connect("close-request", lambda win: loop.quit())

    plan = snapshot()
    render(plan)

    def refresh():
        nonlocal plan
        updated = snapshot()
        if updated != plan:
            plan = updated
            render(plan)
        return plan["waiting"]

    timer = GLib.timeout_add(1000, refresh) if plan["waiting"] else None
    window.present()
    try:
        loop.run()
    finally:
        if timer and plan["waiting"]:
            GLib.source_remove(timer)
    return True
