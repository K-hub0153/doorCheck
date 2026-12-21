#!/bin/bash
# Rebuild the offline fixture with the Android SDK. No Gradle or network needed.
set -euo pipefail
cd "$(dirname "$0")"
sdk=${ANDROID_HOME:-"$HOME/Library/Android/sdk"}
tools="$sdk/build-tools/36.0.0"
jar="$sdk/platforms/android-34/android.jar"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export JAVA_HOME=${JAVA_HOME:-$(/usr/libexec/java_home -v 17)}
export PATH="$JAVA_HOME/bin:$PATH"
javac --release 8 -encoding UTF-8 -classpath "$jar" -d "$tmp" Fixture.java
"$tools/d8" --lib "$jar" --min-api 26 --output "$tmp" "$tmp"/com/weidian/posfixture/*.class
"$tools/aapt" package -f -M AndroidManifest.xml -I "$jar" -F "$tmp/base.apk"
(cd "$tmp" && zip -q base.apk classes.dex)
"$tools/zipalign" -f 4 "$tmp/base.apk" "$tmp/aligned.apk"
"$tools/apksigner" sign --ks "${POS_KEYSTORE:-$HOME/.android/debug.keystore}" \
    --ks-pass env:POS_STORE_PASS --out "$tmp/pos.apk" "$tmp/aligned.apk"
"$tools/apksigner" verify "$tmp/pos.apk"
cp "$tmp/pos.apk" ../../../assets/pos_check/pos.apk

# The Ethernet switch runs independently of the microphone/display APK.
mkdir "$tmp/network"
javac --release 8 -encoding UTF-8 -classpath "$jar" -d "$tmp/network" Ethernet.java
"$tools/d8" --lib "$jar" --min-api 26 --output "$tmp/network" "$tmp/network/com/weidian/posfixture/Ethernet.class"
cp "$tmp/network/classes.dex" ../../../assets/pos_check/ethernet.dex
