"""'Add to VideoShare' button: opens the VideoShare admin Mini App with the links filled in."""
import os
from urllib.parse import urlencode

URL = os.environ.get("VIDEOSHARE_URL", "").strip().rstrip("/")
if URL.endswith("/admin"):
    URL = URL[: -len("/admin")]
if URL and not URL.startswith("https://"):
    URL = "https://" + URL.split("://")[-1]
ENABLED = bool(URL)
LABEL = "➕ Add to VideoShare"


def add_url(name: str, links: list) -> str:
    """links: rows from cluster.link_keyboard; one /stream/ link per server."""
    streams = "\n".join(du.replace("/dl/", "/stream/", 1) for _, du, _, _ in links)
    title = os.path.splitext(name)[0].replace(".", " ").replace("_", " ")
    return f"{URL}/admin?" + urlencode({"title": title, "links": streams})
