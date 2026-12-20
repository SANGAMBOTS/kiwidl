package instagram

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"html"
	"io"
	"net/http"
	"net/url"
	"os/exec"
	"regexp"
	"strings"
	"time"

	"golang.org/x/net/proxy"
)

const (
	defaultBaseURL = "https://www.instagram.com"
	desktopUA      = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
	igAppID        = "936619743392459"
)

var (
	dataSJSRx       = regexp.MustCompile(`(?is)<script[^>]*data-sjs[^>]*>(.*?)</script>`)
	lsdRx           = regexp.MustCompile(`\["LSD",\[\],\{"token":"([^"]+)"`)
	csrfRx          = regexp.MustCompile(`"csrf_token":"([^"]+)"`)
	contextJSONRx   = regexp.MustCompile(`"contextJSON"\s*:\s*"((?:[^"\\]|\\.)*)"`)
	gqlDataMarkerRx = regexp.MustCompile(`"gql_data"\s*:\s*\{`)
	rawVideoURLRx   = regexp.MustCompile(`"video_url"\s*:\s*"((?:https?:\\?/\\?/[^"\\]|\\.)+)"`)
)

// Option configures optional Client behavior.
type Option func(*Client)

// WithCobalt enables optional Cobalt API fallback.
func WithCobalt(apiURL string) Option {
	return func(c *Client) {
		c.cobaltURL = strings.TrimRight(strings.TrimSpace(apiURL), "/")
	}
}

// WithYTDLP overrides the yt-dlp binary name/path.
func WithYTDLP(bin string) Option {
	return func(c *Client) {
		if strings.TrimSpace(bin) != "" {
			c.ytdlpBin = strings.TrimSpace(bin)
		}
	}
}

// Client extracts public Instagram Reels/Posts without any account cookies.
type Client struct {
	baseURL    string
	proxyURL   string
	cobaltURL  string
	ytdlpBin   string
	httpClient *http.Client
	noRedirCli *http.Client
}

// NewClient initializes a cookie-free Instagram extractor with optional HTTP/SOCKS5 proxy support.
func NewClient(proxyURL string, opts ...Option) *Client {
	transport := buildTransport(proxyURL)

	c := &Client{
		baseURL:  defaultBaseURL,
		proxyURL: strings.TrimSpace(proxyURL),
		ytdlpBin: "yt-dlp",
		httpClient: &http.Client{
			Timeout:   25 * time.Second,
			Transport: transport,
		},
		noRedirCli: &http.Client{
			Timeout:   15 * time.Second,
			Transport: transport,
			CheckRedirect: func(req *http.Request, via []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}

	for _, opt := range opts {
		if opt != nil {
			opt(c)
		}
	}
	return c
}

// HTTPClient exposes the configured transport-aware HTTP client for media downloading/proxying.
func (c *Client) HTTPClient() *http.Client {
	return &http.Client{
		Timeout:   0,
		Transport: c.httpClient.Transport,
	}
}

func buildTransport(rawProxy string) *http.Transport {
	tr := &http.Transport{
		MaxIdleConns:        32,
		IdleConnTimeout:     30 * time.Second,
		TLSHandshakeTimeout: 12 * time.Second,
	}

	rawProxy = strings.TrimSpace(rawProxy)
	if rawProxy == "" {
		return tr
	}

	u, err := url.Parse(rawProxy)
	if err != nil {
		return tr
	}

	switch strings.ToLower(u.Scheme) {
	case "socks5", "socks5h":
		var auth *proxy.Auth
		if u.User != nil {
			pass, _ := u.User.Password()
			auth = &proxy.Auth{User: u.User.Username(), Password: pass}
		}
		if dialer, err := proxy.SOCKS5("tcp", u.Host, auth, proxy.Direct); err == nil {
			if ctxDialer, ok := dialer.(proxy.ContextDialer); ok {
				tr.DialContext = ctxDialer.DialContext
			}
		}
	case "http", "https":
		tr.Proxy = http.ProxyURL(u)
	}

	return tr
}

// Resolve resolves any public Instagram Reel/Post/Share URL to direct downloadable media without cookies.
func (c *Client) Resolve(rawInput string) (*MediaResult, error) {
	foundURL, ok := FindInstagramURL(rawInput)
	if !ok {
		return nil, ErrInvalidURL
	}

	shortcode, isShare := ParseShortcode(foundURL)
	if isShare {
		resolvedCode, err := c.resolveShareShortcode(foundURL)
		if err != nil {
			return nil, err
		}
		shortcode = resolvedCode
	}
	if shortcode == "" {
		return nil, ErrInvalidURL
	}

	canonicalURL := fmt.Sprintf("%s/reel/%s/", c.baseURL, shortcode)
	if strings.Contains(foundURL, "/p/") {
		canonicalURL = fmt.Sprintf("%s/p/%s/", c.baseURL, shortcode)
	}

	var lsd, csrf, pageCookies string
	var sawLoginRedirect, sawRateLimit, sawPrivate, sawNotFound, got200 bool

	// Layer 1: Primary reel/post webpage HTML (<script data-sjs> / xig_polaris_media)
	for _, pageURL := range []string{
		fmt.Sprintf("%s/reel/%s/", c.baseURL, shortcode),
		fmt.Sprintf("%s/p/%s/", c.baseURL, shortcode),
	} {
		status, finalURL, body, respCookies, err := c.fetchHTML(pageURL)
		if err != nil {
			continue
		}
		if status == http.StatusOK {
			got200 = true
		}
		if status == http.StatusTooManyRequests {
			sawRateLimit = true
		}
		if status == http.StatusNotFound {
			sawNotFound = true
		}
		if strings.Contains(finalURL, "/accounts/login") {
			sawLoginRedirect = true
		}
		if strings.Contains(body, `"polaris.privatePostPage"`) || strings.Contains(body, `"is_private":true`) {
			sawPrivate = true
		}

		if lsd == "" {
			if m := lsdRx.FindStringSubmatch(body); len(m) == 2 {
				lsd = m[1]
			}
		}
		if csrf == "" {
			if m := csrfRx.FindStringSubmatch(body); len(m) == 2 {
				csrf = m[1]
			} else if ckVal := cookiePairValue(respCookies, "csrftoken"); ckVal != "" {
				csrf = ckVal
			}
		}
		if pageCookies == "" && respCookies != "" {
			pageCookies = respCookies
		}

		if res, ok := extractFromDataSJS(body, shortcode); ok {
			res.OriginalURL = canonicalURL
			res.Source = "web-data-sjs"
			return res, nil
		}
		if res, ok := extractFromEmbedOrJSON(body, shortcode); ok {
			res.OriginalURL = canonicalURL
			res.Source = "web-json"
			return res, nil
		}
	}

	// Layer 2: Public Embed Captioned page (/p/{code}/embed/captioned/)
	for _, embedURL := range []string{
		fmt.Sprintf("%s/p/%s/embed/captioned/", c.baseURL, shortcode),
		fmt.Sprintf("%s/reel/%s/embed/captioned/", c.baseURL, shortcode),
	} {
		status, _, body, _, err := c.fetchHTML(embedURL)
		if err != nil {
			continue
		}
		if status == http.StatusTooManyRequests {
			sawRateLimit = true
		}
		if res, ok := extractFromEmbedOrJSON(body, shortcode); ok {
			res.OriginalURL = canonicalURL
			res.Source = "embed-captioned"
			return res, nil
		}
		if res, ok := extractFromDataSJS(body, shortcode); ok {
			res.OriginalURL = canonicalURL
			res.Source = "embed-data-sjs"
			return res, nil
		}
	}

	// Layer 3: Anonymous GraphQL fallback
	if csrf != "" || lsd != "" {
		if res, rateLimited, ok := c.resolveViaGraphQL(shortcode, lsd, csrf, pageCookies); ok {
			res.OriginalURL = canonicalURL
			res.Source = "graphql"
			return res, nil
		} else if rateLimited {
			sawRateLimit = true
		}
	}

	// Layer 4: Optional Cobalt API fallback
	if c.cobaltURL != "" {
		if res, ok := c.resolveViaCobalt(canonicalURL, shortcode); ok {
			res.OriginalURL = canonicalURL
			res.Source = "cobalt"
			return res, nil
		}
	}

	// Layer 5: Optional yt-dlp binary fallback (no cookies)
	if res, ok := c.resolveViaYTDLP(canonicalURL, shortcode); ok {
		res.OriginalURL = canonicalURL
		res.Source = "yt-dlp"
		return res, nil
	}

	switch {
	case sawPrivate:
		return nil, ErrPrivateOrLogin
	case sawRateLimit || sawLoginRedirect:
		return nil, ErrRateLimited
	case sawNotFound && !got200:
		return nil, ErrNotFound
	default:
		return nil, fmt.Errorf("%w (IP may be temporarily blocked by Instagram; try setting PROXY_URL)", ErrPrivateOrLogin)
	}
}

func cookiePairValue(cookieHeader, name string) string {
	for _, part := range strings.Split(cookieHeader, ";") {
		part = strings.TrimSpace(part)
		if idx := strings.IndexByte(part, '='); idx > 0 {
			if strings.EqualFold(strings.TrimSpace(part[:idx]), name) {
				return strings.TrimSpace(part[idx+1:])
			}
		}
	}
	return ""
}

func (c *Client) resolveShareShortcode(shareURL string) (string, error) {
	curr := shareURL
	for hop := 0; hop < 6; hop++ {
		req, err := http.NewRequest(http.MethodGet, curr, nil)
		if err != nil {
			return "", err
		}
		applyBrowserHeaders(req, "")

		resp, err := c.noRedirCli.Do(req)
		if err != nil {
			return "", fmt.Errorf("failed resolving share link: %w", err)
		}
		resp.Body.Close()

		if resp.StatusCode >= 300 && resp.StatusCode < 400 {
			loc := resp.Header.Get("Location")
			if loc == "" {
				break
			}
			parsedLoc, err := req.URL.Parse(loc)
			if err != nil {
				break
			}
			nextURL := parsedLoc.String()
			if code, isShare := ParseShortcode(nextURL); code != "" && !isShare {
				return code, nil
			}
			curr = nextURL
			continue
		}
		break
	}
	return "", fmt.Errorf("could not extract reel shortcode from share link")
}

func (c *Client) fetchHTML(targetURL string) (status int, finalURL string, body string, cookieHeader string, err error) {
	req, err := http.NewRequest(http.MethodGet, targetURL, nil)
	if err != nil {
		return 0, "", "", "", err
	}
	applyBrowserHeaders(req, "")

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return 0, "", "", "", err
	}
	defer resp.Body.Close()

	rawBytes, err := io.ReadAll(io.LimitReader(resp.Body, 4*1024*1024))
	if err != nil {
		return resp.StatusCode, resp.Request.URL.String(), "", "", err
	}

	var cookiePairs []string
	for _, ck := range resp.Cookies() {
		if ck.Name != "" && ck.Value != "" {
			cookiePairs = append(cookiePairs, ck.Name+"="+ck.Value)
		}
	}

	return resp.StatusCode, resp.Request.URL.String(), string(rawBytes), strings.Join(cookiePairs, "; "), nil
}

func applyBrowserHeaders(req *http.Request, referer string) {
	req.Header.Set("User-Agent", desktopUA)
	req.Header.Set("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8")
	req.Header.Set("Accept-Language", "en-GB,en;q=0.9")
	req.Header.Set("Sec-Ch-Ua", `"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"`)
	req.Header.Set("Sec-Ch-Ua-Mobile", "?0")
	req.Header.Set("Sec-Ch-Ua-Platform", `"macOS"`)
	req.Header.Set("Sec-Fetch-Dest", "document")
	req.Header.Set("Sec-Fetch-Mode", "navigate")
	req.Header.Set("Sec-Fetch-Site", "none")
	req.Header.Set("Sec-Fetch-User", "?1")
	req.Header.Set("Upgrade-Insecure-Requests", "1")
	if referer != "" {
		req.Header.Set("Referer", referer)
	}
}

func extractFromDataSJS(pageHTML, targetShortcode string) (*MediaResult, bool) {
	matches := dataSJSRx.FindAllStringSubmatch(pageHTML, -1)
	var fallback *MediaResult

	for _, m := range matches {
		if len(m) < 2 {
			continue
		}
		rawJSON := strings.TrimSpace(m[1])
		if !strings.Contains(rawJSON, "video_versions") &&
			!strings.Contains(rawJSON, "carousel_media") &&
			!strings.Contains(rawJSON, "shortcode_media") &&
			!strings.Contains(rawJSON, "xig_polaris_media") {
			continue
		}
		var doc any
		if err := json.Unmarshal([]byte(rawJSON), &doc); err != nil {
			continue
		}
		if res, exact := findMediaInJSON(doc, targetShortcode); res != nil && len(res.Items) > 0 {
			if exact {
				return res, true
			}
			if fallback == nil {
				fallback = res
			}
		}
	}

	if fallback != nil {
		return fallback, true
	}
	return nil, false
}

func extractFromEmbedOrJSON(rawHTML, targetShortcode string) (*MediaResult, bool) {
	// 1. Check "contextJSON":"{...}" inside embed scripts
	for _, m := range contextJSONRx.FindAllStringSubmatch(rawHTML, -1) {
		if len(m) < 2 {
			continue
		}
		var inner string
		if err := json.Unmarshal([]byte(`"`+m[1]+`"`), &inner); err != nil {
			continue
		}
		var doc any
		if err := json.Unmarshal([]byte(inner), &doc); err == nil {
			if res, _ := findMediaInJSON(doc, targetShortcode); res != nil && len(res.Items) > 0 {
				return res, true
			}
		}
	}

	// 2. Check inline gql_data object (e.g. __additionalDataLoaded)
	for _, idx := range gqlDataMarkerRx.FindAllStringIndex(rawHTML, -1) {
		start := strings.LastIndex(rawHTML[:idx[0]], "{")
		if start == -1 {
			continue
		}
		if candidate := sliceBalancedJSON(rawHTML[start:]); candidate != "" {
			var doc any
			if err := json.Unmarshal([]byte(candidate), &doc); err == nil {
				if res, _ := findMediaInJSON(doc, targetShortcode); res != nil && len(res.Items) > 0 {
					return res, true
				}
			}
		}
	}

	// 3. Last-resort direct video_url regex inside embed HTML
	if m := rawVideoURLRx.FindStringSubmatch(rawHTML); len(m) == 2 {
		var u string
		if err := json.Unmarshal([]byte(`"`+m[1]+`"`), &u); err == nil {
			u = html.UnescapeString(u)
			if strings.HasPrefix(u, "http") {
				return &MediaResult{
					Shortcode: targetShortcode,
					Items: []MediaItem{{
						Type: MediaVideo,
						URL:  u,
					}},
				}, true
			}
		}
	}

	return nil, false
}

func sliceBalancedJSON(s string) string {
	depth := 0
	inStr := false
	escaped := false
	for i := 0; i < len(s); i++ {
		ch := s[i]
		if escaped {
			escaped = false
			continue
		}
		if ch == '\\' && inStr {
			escaped = true
			continue
		}
		if ch == '"' {
			inStr = !inStr
			continue
		}
		if inStr {
			continue
		}
		if ch == '{' {
			depth++
		} else if ch == '}' {
			depth--
			if depth == 0 {
				return s[:i+1]
			}
		}
	}
	return ""
}

// findMediaInJSON walks parsed JSON recursively, prioritizing objects matching targetShortcode.
func findMediaInJSON(node any, targetShortcode string) (best *MediaResult, exactMatch bool) {
	switch v := node.(type) {
	case map[string]any:
		if res := parseMediaDict(v, targetShortcode); res != nil && len(res.Items) > 0 {
			code := firstString(v, "code", "shortcode")
			if targetShortcode != "" && code == targetShortcode {
				return res, true
			}
			best = res
		}
		for _, child := range v {
			sub, exact := findMediaInJSON(child, targetShortcode)
			if sub != nil && len(sub.Items) > 0 {
				if exact {
					return sub, true
				}
				if best == nil {
					best = sub
				}
			}
		}
	case []any:
		for _, child := range v {
			sub, exact := findMediaInJSON(child, targetShortcode)
			if sub != nil && len(sub.Items) > 0 {
				if exact {
					return sub, true
				}
				if best == nil {
					best = sub
				}
			}
		}
	}
	return best, false
}

func parseMediaDict(obj map[string]any, fallbackCode string) *MediaResult {
	code := firstString(obj, "code", "shortcode")
	if code == "" {
		code = fallbackCode
	}

	res := &MediaResult{
		Shortcode: code,
	}

	// Author metadata (modern user vs legacy owner)
	if u, ok := obj["user"].(map[string]any); ok {
		res.AuthorUsername = firstString(u, "username")
		res.AuthorName = firstString(u, "full_name")
	} else if o, ok := obj["owner"].(map[string]any); ok {
		res.AuthorUsername = firstString(o, "username")
		res.AuthorName = firstString(o, "full_name")
	}

	// Caption metadata
	if capObj, ok := obj["caption"].(map[string]any); ok {
		res.Caption = firstString(capObj, "text")
	} else if capEdges := extractEdges(obj, "edge_media_to_caption"); len(capEdges) > 0 {
		res.Caption = firstString(capEdges[0], "text")
	}

	// 1. Modern carousel_media
	if carousel, ok := obj["carousel_media"].([]any); ok && len(carousel) > 0 {
		for _, rawSlide := range carousel {
			slide, ok := rawSlide.(map[string]any)
			if !ok {
				continue
			}
			if item, ok := extractSingleModernMedia(slide); ok {
				res.Items = append(res.Items, item)
			}
		}
		if len(res.Items) > 0 {
			return res
		}
	}

	// 2. Legacy GraphQL edge_sidecar_to_children
	if sidecarNodes := extractEdges(obj, "edge_sidecar_to_children"); len(sidecarNodes) > 0 {
		for _, node := range sidecarNodes {
			if item, ok := extractSingleLegacyMedia(node); ok {
				res.Items = append(res.Items, item)
			}
		}
		if len(res.Items) > 0 {
			return res
		}
	}

	// 3. Modern single video / photo
	if item, ok := extractSingleModernMedia(obj); ok {
		res.Items = append(res.Items, item)
		return res
	}

	// 4. Legacy GraphQL single video / photo
	if item, ok := extractSingleLegacyMedia(obj); ok {
		res.Items = append(res.Items, item)
		return res
	}

	return nil
}

func dashManifest(obj map[string]any) string {
	if manifest := firstString(obj, "video_dash_manifest"); manifest != "" {
		return manifest
	}
	nested, _ := obj["dash_info"].(map[string]any)
	return firstString(nested, "video_dash_manifest")
}

func extractSingleModernMedia(obj map[string]any) (MediaItem, bool) {
	thumb := bestCandidateURL(obj, "image_versions2", "candidates")
	origW := intValue(obj["original_width"])
	origH := intValue(obj["original_height"])

	if rawVideos, ok := obj["video_versions"].([]any); ok && len(rawVideos) > 0 {
		bestURL, w, h := pickBestVideoVersion(rawVideos)
		versions := make([]VideoVersion, 0, len(rawVideos))
		for _, raw := range rawVideos {
			obj, ok := raw.(map[string]any)
			if !ok {
				continue
			}
			if u := firstString(obj, "url"); u != "" {
				versions = append(versions, VideoVersion{URL: html.UnescapeString(u), Width: intValue(obj["width"]), Height: intValue(obj["height"]), Bitrate: intValue(obj["bitrate"])})
			}
		}
		if bestURL != "" {
			if w == 0 {
				w = origW
			}
			if h == 0 {
				h = origH
			}
			return MediaItem{
				Type:         MediaVideo,
				URL:          bestURL,
				DashManifest: dashManifest(obj),
				Versions:     versions,
				ThumbURL:     thumb,
				Width:        w,
				Height:       h,
			}, true
		}
	}

	// Only treat as standalone photo if image_versions2 is present without video_versions
	if thumb != "" && (obj["media_type"] != nil || obj["taken_at"] != nil) {
		return MediaItem{
			Type:     MediaPhoto,
			URL:      thumb,
			ThumbURL: thumb,
			Width:    origW,
			Height:   origH,
		}, true
	}
	return MediaItem{}, false
}

func extractSingleLegacyMedia(obj map[string]any) (MediaItem, bool) {
	displayURL := firstString(obj, "display_url")
	videoURL := firstString(obj, "video_url")

	if videoURL != "" {
		return MediaItem{
			Type:         MediaVideo,
			URL:          html.UnescapeString(videoURL),
			DashManifest: dashManifest(obj),
			ThumbURL:     html.UnescapeString(displayURL),
		}, true
	}
	if isVideo, ok := obj["is_video"].(bool); ok && !isVideo && displayURL != "" {
		return MediaItem{
			Type:     MediaPhoto,
			URL:      html.UnescapeString(displayURL),
			ThumbURL: html.UnescapeString(displayURL),
		}, true
	}
	return MediaItem{}, false
}

func pickBestVideoVersion(versions []any) (bestURL string, bestW, bestH int) {
	bestScore := -1
	for _, raw := range versions {
		m, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		u := html.UnescapeString(firstString(m, "url"))
		if u == "" {
			continue
		}
		w := intValue(m["width"])
		h := intValue(m["height"])
		score := w * h
		if score == 0 {
			// Fallback priority: type 101 (primary progressive HD) > others
			if intValue(m["type"]) == 101 {
				score = 2
			} else {
				score = 1
			}
		}
		if score > bestScore {
			bestScore = score
			bestURL = u
			bestW = w
			bestH = h
		}
	}
	return bestURL, bestW, bestH
}

func bestCandidateURL(obj map[string]any, outerKey, listKey string) string {
	outer, ok := obj[outerKey].(map[string]any)
	if !ok {
		return ""
	}
	list, ok := outer[listKey].([]any)
	if !ok || len(list) == 0 {
		return ""
	}
	bestURL := ""
	bestArea := -1
	for _, raw := range list {
		cand, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		u := html.UnescapeString(firstString(cand, "url"))
		if u == "" {
			continue
		}
		area := intValue(cand["width"]) * intValue(cand["height"])
		if area > bestArea {
			bestArea = area
			bestURL = u
		}
	}
	return bestURL
}

func extractEdges(obj map[string]any, key string) []map[string]any {
	edgeContainer, ok := obj[key].(map[string]any)
	if !ok {
		return nil
	}
	edges, ok := edgeContainer["edges"].([]any)
	if !ok {
		return nil
	}
	var nodes []map[string]any
	for _, raw := range edges {
		if edge, ok := raw.(map[string]any); ok {
			if node, ok := edge["node"].(map[string]any); ok {
				nodes = append(nodes, node)
			}
		}
	}
	return nodes
}

func firstString(obj map[string]any, keys ...string) string {
	for _, k := range keys {
		if v, ok := obj[k].(string); ok && v != "" {
			return v
		}
	}
	return ""
}

func intValue(v any) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case int64:
		return int(n)
	default:
		return 0
	}
}

func (c *Client) resolveViaGraphQL(shortcode, lsd, csrf, pageCookies string) (*MediaResult, bool, bool) {
	varsJSON, _ := json.Marshal(map[string]any{
		"shortcode":               shortcode,
		"fetch_tagged_user_count": nil,
		"hoisted_comment_id":      nil,
		"hoisted_reply_id":        nil,
	})

	docIDs := []string{"8845758582119845", "10015901848480474"}
	rateLimited := false

	for _, docID := range docIDs {
		form := url.Values{}
		if lsd != "" {
			form.Set("lsd", lsd)
		}
		form.Set("fb_api_caller_class", "RelayModern")
		form.Set("fb_api_req_friendly_name", "PolarisPostActionLoadPostQueryQuery")
		form.Set("server_timestamps", "true")
		form.Set("variables", string(varsJSON))
		form.Set("doc_id", docID)

		req, err := http.NewRequest(http.MethodPost, c.baseURL+"/graphql/query", strings.NewReader(form.Encode()))
		if err != nil {
			continue
		}
		applyBrowserHeaders(req, fmt.Sprintf("%s/p/%s/", c.baseURL, shortcode))
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		req.Header.Set("Origin", c.baseURL)
		req.Header.Set("X-IG-App-ID", igAppID)
		req.Header.Set("X-FB-Friendly-Name", "PolarisPostActionLoadPostQueryQuery")
		req.Header.Set("X-Requested-With", "XMLHttpRequest")
		if lsd != "" {
			req.Header.Set("X-FB-LSD", lsd)
		}
		if csrf != "" {
			req.Header.Set("X-CSRFToken", csrf)
		}
		if pageCookies != "" {
			req.Header.Set("Cookie", pageCookies)
		}

		resp, err := c.httpClient.Do(req)
		if err != nil {
			continue
		}
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 2*1024*1024))
		resp.Body.Close()

		if resp.StatusCode == http.StatusTooManyRequests || resp.StatusCode == http.StatusUnauthorized {
			rateLimited = true
			continue
		}
		if resp.StatusCode != http.StatusOK {
			continue
		}

		var doc any
		if err := json.Unmarshal(body, &doc); err == nil {
			if res, _ := findMediaInJSON(doc, shortcode); res != nil && len(res.Items) > 0 {
				return res, false, true
			}
		}
	}

	return nil, rateLimited, false
}

func (c *Client) resolveViaCobalt(targetURL, shortcode string) (*MediaResult, bool) {
	payload, _ := json.Marshal(map[string]any{
		"url":          targetURL,
		"downloadMode": "auto",
	})
	req, err := http.NewRequest(http.MethodPost, c.cobaltURL+"/", bytes.NewReader(payload))
	if err != nil {
		return nil, false
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return nil, false
	}
	defer resp.Body.Close()

	var parsed struct {
		Status   string `json:"status"`
		URL      string `json:"url"`
		Filename string `json:"filename"`
		Picker   []struct {
			Type  string `json:"type"`
			URL   string `json:"url"`
			Thumb string `json:"thumb"`
		} `json:"picker"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1024*1024)).Decode(&parsed); err != nil {
		return nil, false
	}

	res := &MediaResult{Shortcode: shortcode}
	switch parsed.Status {
	case "tunnel", "redirect":
		if parsed.URL != "" {
			res.Items = append(res.Items, MediaItem{Type: MediaVideo, URL: parsed.URL})
		}
	case "picker":
		for _, p := range parsed.Picker {
			t := MediaPhoto
			if strings.EqualFold(p.Type, "video") {
				t = MediaVideo
			}
			if p.URL != "" {
				res.Items = append(res.Items, MediaItem{Type: t, URL: p.URL, ThumbURL: p.Thumb})
			}
		}
	}
	if len(res.Items) == 0 {
		return nil, false
	}
	return res, true
}

func (c *Client) resolveViaYTDLP(targetURL, shortcode string) (*MediaResult, bool) {
	path, err := exec.LookPath(c.ytdlpBin)
	if err != nil {
		return nil, false
	}

	args := []string{"--no-cookies", "--no-warnings", "--dump-single-json", "-f", "b/bv*+ba/b"}
	if c.proxyURL != "" {
		args = append(args, "--proxy", c.proxyURL)
	}
	args = append(args, targetURL)

	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()

	out, err := exec.CommandContext(ctx, path, args...).Output()
	if err != nil || len(out) == 0 {
		return nil, false
	}

	var parsed struct {
		URL         string `json:"url"`
		Thumbnail   string `json:"thumbnail"`
		Title       string `json:"title"`
		Description string `json:"description"`
		Uploader    string `json:"uploader"`
		UploaderID  string `json:"uploader_id"`
		Width       int    `json:"width"`
		Height      int    `json:"height"`
	}
	if err := json.Unmarshal(out, &parsed); err != nil || parsed.URL == "" {
		return nil, false
	}

	capText := parsed.Description
	if capText == "" {
		capText = parsed.Title
	}
	return &MediaResult{
		Shortcode:      shortcode,
		AuthorUsername: parsed.UploaderID,
		AuthorName:     parsed.Uploader,
		Caption:        capText,
		Items: []MediaItem{{
			Type:     MediaVideo,
			URL:      parsed.URL,
			ThumbURL: parsed.Thumbnail,
			Width:    parsed.Width,
			Height:   parsed.Height,
		}},
	}, true
}
