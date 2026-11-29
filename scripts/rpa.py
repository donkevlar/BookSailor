from urllib.parse import urlencode, urljoin

import json
import logging
import os
from typing import Any

import requests

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class _BrowserlessDriverShim:
    def __init__(self, rpa: "WebsiteNavigationRPA"):
        self._rpa = rpa

    def get(self, url: str):
        self._rpa.current_url = url

    def close(self):
        self._rpa.current_url = None

    def quit(self):
        self.close()


class WebsiteNavigationRPA:
    def __init__(self, base_url, username=None, password=None, download_dir=None):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.title = None
        self.author = None
        self.files_downloaded = False
        self.magnet_link = None
        self.torrent_url = None
        self.current_url = None
        self.download_dir = os.path.abspath(download_dir) if download_dir else None
        self.browserless_token = os.getenv("BROWSERLESS_TOKEN")
        self.browserless_base_url = (
            os.getenv("BROWSERLESS_URL")
            or os.getenv("BROWSERLESS_BASE_URL")
            or "http://localhost:3000"
        ).rstrip("/")
        self.driver = _BrowserlessDriverShim(self)

        if self.download_dir:
            os.makedirs(self.download_dir, exist_ok=True)

    def _function_urls(self) -> list[str]:
        explicit = os.getenv("BROWSERLESS_FUNCTION_URL")
        if explicit:
            return [explicit]

        paths = ("/function", "/chrome/function", "/chromium/function")
        urls = []
        for path in paths:
            url = f"{self.browserless_base_url}{path}"
            if self.browserless_token:
                url = f"{url}?{urlencode({'token': self.browserless_token})}"
            urls.append(url)
        return urls

    def _redact_url(self, url: str) -> str:
        if self.browserless_token and self.browserless_token in url:
            return url.replace(self.browserless_token, "***")
        return url

    def _execute_browserless(self, script: str) -> Any:
        errors = []
        headers = {
            "Content-Type": "application/javascript",
            "Cache-Control": "no-cache",
        }

        for url in self._function_urls():
            safe_url = self._redact_url(url)
            for payload_mode in ("raw", "json"):
                try:
                    if payload_mode == "raw":
                        response = requests.post(url, data=script, headers=headers, timeout=90)
                    else:
                        response = requests.post(url, json={"code": script}, timeout=90)

                    response.raise_for_status()

                    if not response.text.strip():
                        return {}

                    try:
                        return response.json()
                    except ValueError:
                        return {"value": response.text}

                except requests.RequestException as exc:
                    body = ""
                    if getattr(exc, "response", None) is not None:
                        body_text = (exc.response.text or "").strip()
                        if body_text:
                            body = f" ({body_text[:200]})"
                    err_msg = str(exc)
                    if self.browserless_token:
                        err_msg = err_msg.replace(self.browserless_token, "***")
                    errors.append(f"{payload_mode} {safe_url}: {err_msg}{body}")

        raise RuntimeError("Browserless request failed: " + " | ".join(errors))

    @classmethod
    def verify_browserless_connection(cls) -> tuple[bool, str]:
        probe = cls(base_url="https://example.com")
        script = """
export default async ({ page }) => {
  await page.goto('https://example.com', { waitUntil: 'domcontentloaded' });
  return { ok: true, title: await page.title() };
};
""".strip()
        try:
            result = probe._execute_browserless(script)
            title = result.get("title", "unknown")
            return True, f"Browserless reachable (page title: {title})"
        except Exception as exc:
            return False, str(exc)

    def _build_script(self, action: str, **kwargs) -> str:
        payload = {
            "action": action,
            "base_url": self.base_url,
            "login_url": f"{self.base_url}/member/login.php",
            "username": self.username,
            "password": self.password,
            "user_agent": DEFAULT_USER_AGENT,
            **kwargs,
        }
        payload_json = json.dumps(payload)
        return f"""
export default async ({{ page }}) => {{
  const payload = {payload_json};

  const maybeLogin = async () => {{
    if (!payload.username || !payload.password) {{
      return false;
    }}

    await page.goto(payload.login_url, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});
    const usernameField = await page
      .waitForSelector('input.login-input[name="username"]', {{ timeout: 8000 }})
      .catch(() => null);
    if (!usernameField) {{
      return page.url().includes('/member/users/');
    }}

    await page.click('input.login-input[name="username"]', {{ clickCount: 3 }});
    await page.type('input.login-input[name="username"]', payload.username, {{ delay: 25 }});
    await page.click('input.login-input[type="password"]', {{ clickCount: 3 }});
    await page.type('input.login-input[type="password"]', payload.password, {{ delay: 25 }});
    await Promise.all([
      page.click('.login-button'),
      page.waitForNavigation({{ waitUntil: 'domcontentloaded', timeout: 15000 }}).catch(() => null),
    ]);

    return page.url().includes('/member/users/');
  }};

  const extractSearchResults = async () => {{
    return await page.evaluate(() => {{
      const seen = new Set();
      const items = [];
      const posts = Array.from(document.querySelectorAll('div.post'));
      for (const post of posts) {{
        const link = post.querySelector('.postTitle h2 a') || post.querySelector('.postTitle a');
        if (!link) continue;
        const title = (link.textContent || '').replace(/\\s+/g, ' ').trim();
        const url = link.href;
        if (!title || !url || seen.has(url)) continue;
        seen.add(url);
        items.push({{ title, url }});
      }}
      return items;
    }});
  }};

  const pageIndicatesNoResults = async () => {{
    return await page.evaluate(() => {{
      const text = (document.body?.innerText || '').toLowerCase();
      return text.includes('not found') || text.includes('no results') || text.includes('nothing found');
    }});
  }};

  await page.setUserAgent(payload.user_agent);
  await page.setViewport({{ width: 1440, height: 1024 }});

  switch (payload.action) {{
    case 'login': {{
      const loggedIn = await maybeLogin();
      return {{ logged_in: loggedIn, current_url: page.url() }};
    }}

    case 'search': {{
      const cleanQuery = (payload.query || '').replace(/\\s+/g, ' ').trim();
      const searchQuery = cleanQuery.toLowerCase();
      const params = new URLSearchParams({{ s: searchQuery, cat: 'undefined,undefined' }});
      const searchUrl = `${{payload.base_url}}/?${{params.toString()}}`;

      const verifySearchApplied = async () => {{
        const currentUrl = page.url();
        const inputVal = await page
          .$eval('input[name="s"]', (el) => (el.value || '').trim().toLowerCase())
          .catch(() => '');
        const pageTitle = (await page.title().catch(() => '')).toLowerCase();
        const urlHasQuery = currentUrl.includes('s=');
        const inputMatches = Boolean(inputVal) && (inputVal === searchQuery || searchQuery.includes(inputVal));
        const titleMatches = pageTitle.includes(searchQuery) || pageTitle.includes('search');
        return {{
          applied: urlHasQuery && (inputMatches || titleMatches),
          inputVal,
          pageTitle,
        }};
      }};

      let response = await page.goto(searchUrl, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});
      if (page.url().includes('/member/login')) {{
        await maybeLogin();
        response = await page.goto(searchUrl, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});
      }}

      await page.waitForSelector('div.post, #content, input[name="s"]', {{ timeout: 12000 }}).catch(() => null);
      let check = await verifySearchApplied();
      let results = await extractSearchResults();
      let notFound = await pageIndicatesNoResults();

      if (!check.applied || (results.length === 0 && !notFound)) {{
        const searchInput = await page.$('input[name="s"]');
        if (searchInput) {{
          await searchInput.click({{ clickCount: 3 }});
          await page.keyboard.press('Backspace');
          await searchInput.type(cleanQuery, {{ delay: 20 }});
          const submitBtn = await page.$('.searchSubmit, input[type="submit"]');
          if (submitBtn) {{
            await Promise.all([
              submitBtn.click(),
              page.waitForNavigation({{ waitUntil: 'domcontentloaded', timeout: 15000 }}).catch(() => null),
            ]);
          }} else {{
            await Promise.all([
              page.keyboard.press('Enter'),
              page.waitForNavigation({{ waitUntil: 'domcontentloaded', timeout: 15000 }}).catch(() => null),
            ]);
          }}
          await page.waitForSelector('div.post, #content', {{ timeout: 10000 }}).catch(() => null);
          check = await verifySearchApplied();
          results = await extractSearchResults();
          notFound = await pageIndicatesNoResults();
        }}
      }}

      return {{
        results: check.applied ? results : [],
        search_applied: check.applied,
        input_value: check.inputVal,
        not_found: notFound,
        http_status: response ? response.status() : null,
        page_title: await page.title().catch(() => null),
        current_url: page.url(),
      }};
    }}

    case 'post_info': {{
      await maybeLogin();
      await page.goto(payload.url, {{ waitUntil: 'domcontentloaded' }});
      await page.waitForSelector('h1[itemprop="name"]', {{ timeout: 10000 }});
      const info = await page.evaluate(() => {{
        const title = document.querySelector('h1[itemprop="name"]')?.textContent?.trim() ?? null;
        const author = document.querySelector('span.author')?.textContent?.trim() ?? null;
        return {{ title, author }};
      }});
      return {{ ...info, current_url: page.url() }};
    }}

    case 'download': {{
      const loggedIn = await maybeLogin();
      await page.goto(payload.url, {{ waitUntil: 'domcontentloaded', timeout: 30000 }});

      const info = await page.evaluate(() => {{
        const title = document.querySelector('h1[itemprop="name"]')?.textContent?.trim() ?? null;
        const author = document.querySelector('span.author')?.textContent?.trim() ?? null;
        return {{ title, author }};
      }});

      let magnetLink = null;
      const magnetButton = await page.$('[id*="magnetLink"]');
      if (magnetButton) {{
        await magnetButton.click();
        await page
          .waitForSelector('#magnetIcon[href^="magnet:"]', {{ timeout: 8000 }})
          .catch(() => null);
        magnetLink = await page
          .$eval('#magnetIcon[href^="magnet:"]', (el) => el.getAttribute('href'))
          .catch(() => null);
      }}

      if (!magnetLink) {{
        magnetLink = await page.evaluate((fallbackTitle) => {{
          const rows = Array.from(document.querySelectorAll('table.torrent_info tr, tr'));
          let infoHash = null;
          const trackers = [];
          for (const row of rows) {{
            const cells = row.querySelectorAll('td');
            if (cells.length < 2) continue;
            const label = (cells[0].textContent || '').trim().toLowerCase();
            const value = (cells[1].textContent || '').trim();
            if (label.includes('info hash') && /^[a-fA-F0-9]{{40}}$/.test(value)) {{
              infoHash = value.toLowerCase();
            }} else if (label.includes('tracker') && /^(udp|http|https):\\/\\//i.test(value)) {{
              trackers.push(value);
            }}
          }}
          if (!infoHash) return null;
          const params = new URLSearchParams();
          if (fallbackTitle) params.set('dn', fallbackTitle);
          for (const tr of trackers) params.append('tr', tr);
          const suffix = params.toString();
          return `magnet:?xt=urn:btih:${{infoHash}}${{suffix ? '&' + suffix : ''}}`;
        }}, info.title || '');
      }}

      let torrentUrl = null;
      if (!magnetLink) {{
        torrentUrl = await page.evaluate(() => {{
          const links = Array.from(document.querySelectorAll('a'));
          const match = links.find((a) => (a.textContent || '').includes('Torrent Free Downloads'));
          return match ? match.getAttribute('href') : null;
        }});
      }}

      return {{
        ...info,
        logged_in: loggedIn,
        magnet_link: magnetLink,
        torrent_url: torrentUrl,
        current_url: page.url(),
      }};
    }}

    default:
      throw new Error(`Unsupported action: ${{payload.action}}`);
  }}
}};
""".strip()

    def quit_current_session(self):
        try:
            logger.info("Quitting browserless session.")
            self.driver.quit()
        except Exception as e:
            logger.error(f"Error with quitting current session. {e}")

    def handle_login(self):
        try:
            result = self._execute_browserless(self._build_script("login"))
            logged_in = bool(result.get("logged_in"))
            self.current_url = result.get("current_url")
            if logged_in:
                logger.info("Login successful")
            else:
                logger.info("No login required or login could not be verified")
            return logged_in
        except Exception as e:
            logger.error(f"Error logging into audiobook bay! {e}")
            return False

    def nav_login_page(self):
        self.current_url = f"{self.base_url}/member/login.php"
        logger.info("Prepared login page navigation for Browserless.")

    def get_search_result_titles(self, query):
        clean_query = " ".join((query or "").split())
        if not clean_query:
            return []

        logger.info(f"Searching for: {clean_query}")

        last_exc = None
        for attempt in range(1, 3):
            try:
                result = self._execute_browserless(self._build_script("search", query=clean_query))
                self.current_url = result.get("current_url")
                results = result.get("results", [])
                parsed = [
                    (item["title"], item["url"])
                    for item in results
                    if item.get("title") and item.get("url")
                ]
                logger.info(
                    f"Search for '{clean_query}' found {len(parsed)} post(s) "
                    f"(attempt {attempt}, applied={result.get('search_applied')}, "
                    f"input={result.get('input_value')!r}, status={result.get('http_status')}, "
                    f"title={result.get('page_title')!r}, url={self.current_url})"
                )
                if parsed or result.get("not_found") or attempt == 2:
                    return parsed
                logger.warning(
                    f"Search for '{clean_query}' returned 0 posts without a 'not found' page; retrying..."
                )
            except Exception as e:
                last_exc = e
                logger.warning(f"Search attempt {attempt} failed for '{clean_query}': {e}")

        if last_exc is not None:
            logger.error(f"Error during search for '{clean_query}': {last_exc}")
            raise last_exc
        return []

    def get_post_info(self):
        if not self.current_url:
            logger.error("No current URL set before requesting post info.")
            return None

        try:
            result = self._execute_browserless(self._build_script("post_info", url=self.current_url))
            self.current_url = result.get("current_url")
            self.title = result.get("title")
            self.author = result.get("author")
            return self.title, self.author
        except Exception as e:
            logger.error(f"Could not find title or author due to an error... {e}")
            return None

    def process_post_by_url(self, title, url):
        logger.info(f"Processing download for: {title}")
        self.title = title
        self.current_url = url
        return self.process_download_page()

    def fetch_book_download(self, url: str) -> dict[str, Any]:
        """Fetch book metadata and download target (magnet or torrent URL) in a single Browserless call."""
        self.current_url = url
        download_target = self.process_download_page()
        return {
            "title": self.title,
            "author": self.author,
            "magnet_link": self.magnet_link,
            "torrent_url": self.torrent_url,
            "download_target": download_target,
        }

    def process_download_page(self):
        self.files_downloaded = False
        self.magnet_link = None
        self.torrent_url = None

        if not self.current_url:
            raise ValueError("No current URL set for download processing.")

        logger.info("Processing download page")

        try:
            result = self._execute_browserless(self._build_script("download", url=self.current_url))
            self.current_url = result.get("current_url")
            logger.info(
                f"Download page processed (logged_in={result.get('logged_in')}, url={self.current_url})"
            )
            if result.get("title"):
                self.title = result.get("title")
            if result.get("author"):
                self.author = result.get("author")
            self.magnet_link = result.get("magnet_link")

            if self.magnet_link:
                logger.info(f"Successfully retrieved magnet link: {self.magnet_link}")
                return self.magnet_link

            torrent_url = result.get("torrent_url")
            if torrent_url:
                if not torrent_url.startswith("http"):
                    torrent_url = urljoin(self.base_url, torrent_url)
                self.torrent_url = torrent_url
                logger.info(f"Found torrent download URL: {torrent_url}")
                return torrent_url

            logger.error("No magnet link or torrent URL found on download page.")
            return None

        except Exception as e:
            logger.error(f"Error on download page: {e}")
            raise


if __name__ == "__main__":
    print("Where's RACHEL!!!!!")
