use axum::{
    extract::Json,
    http::StatusCode,
    routing::{get, post},
    Router,
};
use once_cell::sync::Lazy;
use regex::Regex;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::net::SocketAddr;

static YT_ID_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})").unwrap()
});

static HTTP: Lazy<Client> = Lazy::new(|| {
    Client::builder()
        .timeout(std::time::Duration::from_secs(15))
        .build()
        .unwrap()
});

#[derive(Deserialize)]
struct ExtractReq {
    url: String,
}

#[derive(Deserialize)]
struct SearchReq {
    query: String,
}

#[derive(Serialize)]
struct FormatInfo {
    itag: i64,
    quality: String,
    mime_type: String,
    url: String,
    has_video: bool,
    has_audio: bool,
    bitrate: i64,
}

#[derive(Serialize)]
struct ExtractResp {
    success: bool,
    engine: &'static str,
    title: Option<String>,
    duration: Option<i64>,
    thumbnail: Option<String>,
    best_video_url: Option<String>,
    best_audio_url: Option<String>,
    formats: Vec<FormatInfo>,
    error: Option<String>,
}

async fn health() -> Json<Value> {
    Json(json!({"status": "ok", "engine": "rust-extractor"}))
}

fn extract_yt_id(url: &str) -> Option<String> {
    YT_ID_RE
        .captures(url)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
}

async fn extract_youtube(video_id: &str) -> Result<ExtractResp, String> {
    // Use Innertube IOS/ANDROID clients for direct high-quality streams without JS cipher
    let clients = [
        ("IOS", "19.29.1", "com.google.ios.youtube/19.29.1 (iPhone16,2; U; CPU iOS 17_5_1 like Mac OS X;)"),
        ("ANDROID", "19.29.37", "com.google.android.youtube/19.29.37 (Linux; U; Android 14) gzip"),
        ("TVHTML5_SIMPLY_EMBEDDED_PLAYER", "2.0", "Mozilla/5.0 (SMART-TV; Linux; Tizen 6.5) AppleWebKit/537.36"),
    ];

    for (client_name, client_ver, ua) in clients {
        let body = json!({
            "videoId": video_id,
            "context": {
                "client": {
                    "clientName": client_name,
                    "clientVersion": client_ver,
                    "hl": "en",
                    "gl": "US"
                }
            }
        });

        let res = HTTP
            .post("https://www.youtube.com/youtubei/v1/player?prettyPrint=false")
            .header("User-Agent", ua)
            .header("Content-Type", "application/json")
            .json(&body)
            .send()
            .await;

        let Ok(resp) = res else { continue };
        let Ok(data) = resp.json::<Value>().await else { continue };

        let status = data["playabilityStatus"]["status"].as_str().unwrap_or("");
        if status != "OK" {
            continue;
        }

        let title = data["videoDetails"]["title"].as_str().map(|s| s.to_string());
        let duration = data["videoDetails"]["lengthSeconds"]
            .as_str()
            .and_then(|s| s.parse::<i64>().ok());
        let thumbnail = data["videoDetails"]["thumbnail"]["thumbnails"]
            .as_array()
            .and_then(|arr| arr.last())
            .and_then(|t| t["url"].as_str())
            .map(|s| s.to_string());

        let mut formats = Vec::new();
        let mut best_video_url: Option<String> = None;
        let mut best_video_bitrate: i64 = -1;
        let mut best_audio_url: Option<String> = None;
        let mut best_audio_bitrate: i64 = -1;

        for key in ["adaptiveFormats", "formats"] {
            if let Some(arr) = data["streamingData"][key].as_array() {
                for f in arr {
                    let Some(url) = f["url"].as_str() else { continue };
                    let mime = f["mimeType"].as_str().unwrap_or("").to_string();
                    let itag = f["itag"].as_i64().unwrap_or(0);
                    let bitrate = f["bitrate"].as_i64().unwrap_or(0);
                    let quality = f["qualityLabel"]
                        .as_str()
                        .or_else(|| f["audioQuality"].as_str())
                        .unwrap_or("unknown")
                        .to_string();
                    let has_video = mime.starts_with("video/");
                    let has_audio = mime.starts_with("audio/") || f["audioChannels"].as_i64().unwrap_or(0) > 0;

                    if has_video && bitrate > best_video_bitrate {
                        best_video_bitrate = bitrate;
                        best_video_url = Some(url.to_string());
                    }
                    if mime.starts_with("audio/") && bitrate > best_audio_bitrate {
                        best_audio_bitrate = bitrate;
                        best_audio_url = Some(url.to_string());
                    }

                    formats.push(FormatInfo {
                        itag,
                        quality,
                        mime_type: mime,
                        url: url.to_string(),
                        has_video,
                        has_audio,
                        bitrate,
                    });
                }
            }
        }

        if !formats.is_empty() {
            return Ok(ExtractResp {
                success: true,
                engine: "rust-extractor",
                title,
                duration,
                thumbnail,
                best_video_url,
                best_audio_url,
                formats,
                error: None,
            });
        }
    }

    Err("YouTube Innertube extraction failed".to_string())
}

async fn extract_handler(Json(req): Json<ExtractReq>) -> (StatusCode, Json<ExtractResp>) {
    let url = req.url.trim();
    if let Some(vid) = extract_yt_id(url) {
        match extract_youtube(&vid).await {
            Ok(resp) => return (StatusCode::OK, Json(resp)),
            Err(e) => {
                return (
                    StatusCode::BAD_GATEWAY,
                    Json(ExtractResp {
                        success: false,
                        engine: "rust-extractor",
                        title: None,
                        duration: None,
                        thumbnail: None,
                        best_video_url: None,
                        best_audio_url: None,
                        formats: vec![],
                        error: Some(e),
                    }),
                )
            }
        }
    }

    (
        StatusCode::BAD_REQUEST,
        Json(ExtractResp {
            success: false,
            engine: "rust-extractor",
            title: None,
            duration: None,
            thumbnail: None,
            best_video_url: None,
            best_audio_url: None,
            formats: vec![],
            error: Some("Unsupported URL for Rust extractor (use yt-dlp fallback)".to_string()),
        }),
    )
}

fn find_first_video_id(val: &Value) -> Option<String> {
    match val {
        Value::Object(map) => {
            if let Some(vid) = map.get("videoId").and_then(|v| v.as_str()) {
                if vid.len() == 11 {
                    return Some(vid.to_string());
                }
            }
            for v in map.values() {
                if let Some(found) = find_first_video_id(v) {
                    return Some(found);
                }
            }
            None
        }
        Value::Array(arr) => {
            for v in arr {
                if let Some(found) = find_first_video_id(v) {
                    return Some(found);
                }
            }
            None
        }
        _ => None,
    }
}

async fn search_handler(Json(req): Json<SearchReq>) -> (StatusCode, Json<ExtractResp>) {
    let query = req.query.trim();
    if query.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(ExtractResp {
                success: false,
                engine: "rust-extractor",
                title: None,
                duration: None,
                thumbnail: None,
                best_video_url: None,
                best_audio_url: None,
                formats: vec![],
                error: Some("Empty search query".to_string()),
            }),
        );
    }

    let body = json!({
        "query": query,
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20240726.00.00",
                "hl": "en",
                "gl": "US"
            }
        }
    });

    if let Ok(resp) = HTTP
        .post("https://www.youtube.com/youtubei/v1/search?prettyPrint=false")
        .header("Content-Type", "application/json")
        .json(&body)
        .send()
        .await
    {
        if let Ok(data) = resp.json::<Value>().await {
            if let Some(vid) = find_first_video_id(&data) {
                if let Ok(extracted) = extract_youtube(&vid).await {
                    return (StatusCode::OK, Json(extracted));
                }
            }
        }
    }

    (
        StatusCode::BAD_GATEWAY,
        Json(ExtractResp {
            success: false,
            engine: "rust-extractor",
            title: None,
            duration: None,
            thumbnail: None,
            best_video_url: None,
            best_audio_url: None,
            formats: vec![],
            error: Some("YouTube Innertube search failed".to_string()),
        }),
    )
}

#[tokio::main]
async fn main() {
    let app = Router::new()
        .route("/health", get(health))
        .route("/extract", post(extract_handler))
        .route("/search", post(search_handler));

    let addr = SocketAddr::from(([127, 0, 0, 1], 8001));
    println!("[rust-extractor] Listening on http://{}", addr);
    let listener = tokio::net::TcpListener::bind(addr).await.unwrap();
    axum::serve(listener, app).await.unwrap();
}
