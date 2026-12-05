package instagram

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"strings"
)

// DownloadFile downloads a media URL to destPath, enforcing maxBytes when > 0.
func (c *Client) DownloadFile(ctx context.Context, mediaURL, destPath string, maxBytes int64) (written int64, contentType string, err error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, mediaURL, nil)
	if err != nil {
		return 0, "", err
	}
	req.Header.Set("User-Agent", desktopUA)

	cli := c.HTTPClient()
	resp, err := cli.Do(req)
	if err != nil {
		return 0, "", err
	}
	defer resp.Body.Close()

	if resp.StatusCode >= 400 {
		return 0, "", fmt.Errorf("CDN returned HTTP %d", resp.StatusCode)
	}

	if maxBytes > 0 && resp.ContentLength > maxBytes {
		return resp.ContentLength, resp.Header.Get("Content-Type"), ErrTooLarge
	}

	out, err := os.Create(destPath)
	if err != nil {
		return 0, "", err
	}
	defer func() {
		_ = out.Close()
		if err != nil {
			_ = os.Remove(destPath)
		}
	}()

	var reader io.Reader = resp.Body
	if maxBytes > 0 {
		reader = io.LimitReader(resp.Body, maxBytes+1)
	}

	n, copyErr := io.Copy(out, reader)
	if copyErr != nil {
		err = copyErr
		return n, "", err
	}
	if maxBytes > 0 && n > maxBytes {
		err = ErrTooLarge
		return n, resp.Header.Get("Content-Type"), err
	}

	return n, resp.Header.Get("Content-Type"), nil
}

// ExtractMP3 converts an input video file or URL into an MP3 file using ffmpeg.
func ExtractMP3(ctx context.Context, ffmpegBin, inputPathOrURL, destMP3 string) error {
	if strings.TrimSpace(ffmpegBin) == "" {
		ffmpegBin = "ffmpeg"
	}
	binPath, err := exec.LookPath(ffmpegBin)
	if err != nil {
		return fmt.Errorf("ffmpeg is required for MP3 extraction: %w", err)
	}

	args := []string{"-y", "-loglevel", "error", "-i", inputPathOrURL, "-vn", "-acodec", "libmp3lame", "-q:a", "2", destMP3}
	cmd := exec.CommandContext(ctx, binPath, args...)
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("ffmpeg failed: %v (%s)", err, strings.TrimSpace(string(out)))
	}
	return nil
}
