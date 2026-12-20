package instagram

import "errors"

type MediaType string

const (
	MediaVideo MediaType = "video"
	MediaPhoto MediaType = "photo"
)

type VideoVersion struct {
	URL     string `json:"url"`
	Width   int    `json:"width"`
	Height  int    `json:"height"`
	Bitrate int    `json:"bitrate"`
}

// MediaItem represents a downloadable video or photo slide from Instagram.
type MediaItem struct {
	Type         MediaType
	URL          string
	ThumbURL     string
	Width        int
	Height       int
	DashManifest string
	Versions     []VideoVersion
}

// MediaResult holds resolved metadata and playable/downloadable items for a post or reel.
type MediaResult struct {
	Shortcode      string
	OriginalURL    string
	AuthorUsername string
	AuthorName     string
	Caption        string
	Items          []MediaItem
	Source         string // Which extractor layer succeeded (e.g. "data-sjs", "embed", "graphql", "cobalt", "yt-dlp")
}

// PrimaryVideo returns the first video item if present.
func (r *MediaResult) PrimaryVideo() (MediaItem, bool) {
	for _, it := range r.Items {
		if it.Type == MediaVideo && it.URL != "" {
			return it, true
		}
	}
	return MediaItem{}, false
}

var (
	ErrInvalidURL     = errors.New("no valid Instagram reel/post URL found")
	ErrPrivateOrLogin = errors.New("this post is private or Instagram requested login")
	ErrRateLimited    = errors.New("Instagram rate-limited this server IP (configure PROXY_URL on VPS)")
	ErrNotFound       = errors.New("post/reel not found or deleted")
	ErrTooLarge       = errors.New("media exceeds direct Telegram upload limit")
)
