cask "driveflow" do
  arch arm: "arm64", intel: "x86_64"

  version :latest
  sha256 :no_check

  url "https://github.com/monet88/photodrive/releases/latest/download/DriveFlow-macOS-#{arch}.dmg"
  name "DriveFlow"
  desc "High-speed Google Drive downloader, photo gallery viewer, and two-pane manager"
  homepage "https://github.com/monet88/photodrive"

  app "DriveFlow.app"

  postflight_steps do
    run "/usr/bin/xattr",
        args:         ["-rd", "com.apple.quarantine", "{{appdir}}/DriveFlow.app"],
        must_succeed: false
  end

  zap trash: [
    "~/Library/Application Support/DriveDownloader",
    "~/Library/Caches/DriveDownloader",
    "~/Library/Preferences/com.driveflow.app.plist",
    "~/Library/Saved Application State/com.driveflow.app.savedState",
  ]
end
