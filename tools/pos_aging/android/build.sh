#!/bin/bash
# Offline build with Android SDK and a local signing key.
set -euo pipefail
cd "$(dirname "$0")"
sdk=${ANDROID_HOME:-"$HOME/Library/Android/sdk"}
tools="$sdk/build-tools/${BUILD_TOOLS:-36.0.0}"
jar="$sdk/platforms/android-34/android.jar"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export JAVA_HOME=${JAVA_HOME:-$(/usr/libexec/java_home -v 17)}
export PATH="$JAVA_HOME/bin:$PATH"
javac --release 8 -encoding UTF-8 -classpath "$jar" -d "$tmp" ./*.java
"$tools/d8" --lib "$jar" --min-api 26 --output "$tmp" "$tmp"/com/weidian/posaging/*.class
"$tools/aapt" package -f -M AndroidManifest.xml -I "$jar" -F "$tmp/base.apk"
(cd "$tmp" && zip -q base.apk classes.dex)
"$tools/zipalign" -f 4 "$tmp/base.apk" "$tmp/aligned.apk"
"$tools/apksigner" sign --ks "${POS_AGING_KEYSTORE:-$HOME/.android/debug.keystore}" \
    --ks-pass env:POS_AGING_STORE_PASS --out "$tmp/pos-aging.apk" "$tmp/aligned.apk"
"$tools/apksigner" verify "$tmp/pos-aging.apk"
mkdir -p ../../../assets/pos_aging
cp "$tmp/pos-aging.apk" ../../../assets/pos_aging/
