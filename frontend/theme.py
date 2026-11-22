from pathlib import Path

# Order matches the CSS custom properties below.
PALETTES = {
    "Dark": (
        "#101923", "#182532", "#202f3e", "#354858", "#eff5fa", "#b2c1cf",
        "#65deca", "#082924", "#203e40", "#ffd28b", "#ffc1bc", "#422a30",
    ),
    "Light": (
        "#f6f5f0", "#ffffff", "#edf2f3", "#c2cdd3", "#152c42", "#475c70",
        "#00685e", "#ffffff", "#ddf2ed", "#754700", "#862d2d", "#fae7e6",
    ),
}
TOKEN_NAMES = (
    "page", "surface", "inset", "line", "text", "muted",
    "accent", "on-accent", "tint", "review", "danger", "danger-bg",
)
STYLES = Path(__file__).with_name("dashboard.css").read_text(encoding="utf-8")


def theme_css(theme):
    tokens = "".join(f"--scribe-{name}:{value};" for name, value in zip(TOKEN_NAMES, PALETTES[theme]))
    return f"<style>:root{{color-scheme:{theme.lower()};{tokens}}}{STYLES}</style>"
