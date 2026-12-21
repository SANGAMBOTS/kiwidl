package main

import (
	"encoding/json"
	"log"
	"net/http"
	"os"

	"anayareels-bot/internal/instagram"
)

type extractReq struct {
	URL string `json:"url"`
}

type extractResp struct {
	Album        []map[string]any         `json:"album,omitempty"`
	Versions     []instagram.VideoVersion `json:"video_versions,omitempty"`
	Success      bool                     `json:"success"`
	VideoURL     string                   `json:"video_url,omitempty"`
	Width        int                      `json:"width,omitempty"`
	Height       int                      `json:"height,omitempty"`
	DashManifest string                   `json:"video_dash_manifest,omitempty"`
	Thumbnail    string                   `json:"thumbnail,omitempty"`
	Title        string                   `json:"title,omitempty"`
	Author       string                   `json:"author,omitempty"`
	Error        string                   `json:"error,omitempty"`
}

func main() {
	client := instagram.NewClient(os.Getenv("IG_PROXY_URL"))

	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"status":"ok","engine":"ig-extractor"}`))
	})
	mux.HandleFunc("/extract", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		var req extractReq
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.URL == "" {
			w.WriteHeader(http.StatusBadRequest)
			_ = json.NewEncoder(w).Encode(extractResp{Success: false, Error: "invalid url"})
			return
		}
		media, err := client.Resolve(req.URL)
		if err != nil || media == nil {
			errMsg := "extraction failed"
			if err != nil {
				errMsg = err.Error()
			}
			w.WriteHeader(http.StatusBadGateway)
			_ = json.NewEncoder(w).Encode(extractResp{Success: false, Error: errMsg})
			return
		}
		var album []map[string]any
		if len(media.Items) > 1 || (len(media.Items) == 1 && media.Items[0].Type == instagram.MediaPhoto) {
			for _, item := range media.Items {
				if item.Type == instagram.MediaVideo {
					album = append(album, map[string]any{"video_url": item.URL, "video_versions": item.Versions, "video_dash_manifest": item.DashManifest, "width": item.Width, "height": item.Height})
				} else if item.Type == instagram.MediaPhoto {
					album = append(album, map[string]any{"photo": item.URL})
				}
			}
		}
		vid, ok := media.PrimaryVideo()
		if !ok && len(album) > 0 {
			_ = json.NewEncoder(w).Encode(extractResp{Success: true, Album: album, Title: media.Caption, Author: media.AuthorUsername})
			return
		}
		if !ok || vid.URL == "" {
			w.WriteHeader(http.StatusBadGateway)
			_ = json.NewEncoder(w).Encode(extractResp{Success: false, Error: "no video found"})
			return
		}
		_ = json.NewEncoder(w).Encode(extractResp{
			Success: true,
			Album:   album, Versions: vid.Versions,
			VideoURL: vid.URL,
			Width:    vid.Width, Height: vid.Height, DashManifest: vid.DashManifest,
			Thumbnail: vid.ThumbURL,
			Title:     media.Caption,
			Author:    media.AuthorUsername,
		})
	})

	log.Println("[ig-extractor] Listening on http://127.0.0.1:8002")
	log.Fatal(http.ListenAndServe("127.0.0.1:8002", mux))
}
