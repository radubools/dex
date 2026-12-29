output "url" {
  description = "The page — Hosting, on the authDomain's own domain, where the sign-in helper is first-party."
  value       = "https://${var.project_id}.firebaseapp.com"
}

output "bucket_url" {
  description = "The same page from the bucket — still served, but the auth helper is third-party there and browsers that partition cross-site storage break its sign-in; the Hosting URL is the one to hand out."
  value       = "https://storage.googleapis.com/${google_storage_bucket.web.name}/index.html"
}

output "local_service_account" {
  value = google_service_account.local.email
}

output "local_config" {
  description = "~/.config/dex/remote.json for every machine that serves remote tasks."
  value = {
    gcpProject  = var.project_id
    bucket      = google_storage_bucket.files.name
    topic       = google_pubsub_topic.tasks.name
    credentials = "remote-sa.json"
  }
}

output "oauth_redirect_uri" {
  description = "Add this to the Google OAuth client's authorised redirect URIs."
  value       = "https://${var.project_id}.firebaseapp.com/__/auth/handler"
}

output "native_games" {
  description = "Per native game: the values its Info.plist needs (public; the API key is restricted to the app)."
  value = {
    for bundle, cfg in data.google_firebase_apple_app_config.games : bundle => {
      for line in regexall("<key>(CLIENT_ID|REVERSED_CLIENT_ID|API_KEY|GOOGLE_APP_ID)</key>\\s*<string>([^<]+)</string>", base64decode(cfg.config_file_contents)) :
      line[0] => line[1]
    }
  }
}
