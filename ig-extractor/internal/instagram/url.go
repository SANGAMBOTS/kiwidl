package instagram

import (
	"net/url"
	"regexp"
	"strings"
)

var (
	igURLPattern       = regexp.MustCompile(`https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/[^\s<>"']+`)
	shortcodePattern   = regexp.MustCompile(`^/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{5,32})(?:/|$)`)
	sharePathPattern   = regexp.MustCompile(`^/share/(?:r|reel|p)/([A-Za-z0-9_-]{5,32})(?:/|$)`)
	userShortcodePath  = regexp.MustCompile(`^/[A-Za-z0-9._]+/(?:reel|p|tv)/([A-Za-z0-9_-]{5,32})(?:/|$)`)
	allowedShortcodeRx = regexp.MustCompile(`^[A-Za-z0-9_-]{5,32}$`)
)

// FindInstagramURL finds and trims the first Instagram URL inside arbitrary text.
func FindInstagramURL(text string) (string, bool) {
	m := igURLPattern.FindString(text)
	if m == "" {
		return "", false
	}
	m = strings.TrimRight(m, ".,!?;:)>]\"'")
	return m, true
}

// ParseShortcode extracts a canonical post/reel shortcode or identifies a /share/... link.
func ParseShortcode(rawURL string) (shortcode string, isShare bool) {
	u, err := url.Parse(strings.TrimSpace(rawURL))
	if err != nil {
		return "", false
	}

	path := u.Path
	if sharePathPattern.MatchString(path) {
		return "", true
	}
	if m := shortcodePattern.FindStringSubmatch(path); len(m) == 2 {
		return m[1], false
	}
	if m := userShortcodePath.FindStringSubmatch(path); len(m) == 2 {
		return m[1], false
	}

	// Handle /accounts/login/?next=/reel/<CODE>/ redirects cleanly.
	if next := u.Query().Get("next"); next != "" {
		if decoded, err := url.QueryUnescape(next); err == nil {
			if code := extractShortcodeFromPath(decoded); code != "" {
				return code, false
			}
		}
		if code := extractShortcodeFromPath(next); code != "" {
			return code, false
		}
	}

	return "", false
}

func extractShortcodeFromPath(pathOrURL string) string {
	u, err := url.Parse(pathOrURL)
	path := pathOrURL
	if err == nil && u.Path != "" {
		path = u.Path
	}
	if m := shortcodePattern.FindStringSubmatch(path); len(m) == 2 && allowedShortcodeRx.MatchString(m[1]) {
		return m[1]
	}
	if m := userShortcodePath.FindStringSubmatch(path); len(m) == 2 && allowedShortcodeRx.MatchString(m[1]) {
		return m[1]
	}
	return ""
}
