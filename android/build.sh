#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
SDK="${ANDROID_HOME:-$HOME/Android/Sdk}"
BUILD_TOOLS="$SDK/build-tools/36.0.0"
PLATFORM_JAR="$SDK/platforms/android-36/android.jar"

AAPT2="$BUILD_TOOLS/aapt2"
D8="$BUILD_TOOLS/d8"
ZIPALIGN="$BUILD_TOOLS/zipalign"
APKSIGNER="$BUILD_TOOLS/apksigner"

BUILD_DIR="$ROOT/build"
GEN_DIR="$BUILD_DIR/gen"
OBJ_DIR="$BUILD_DIR/obj"
DEX_DIR="$BUILD_DIR/dex"
DIST_DIR="$ROOT/dist"
KEYSTORE="$ROOT/.keystore.jks"
KEY_ALIAS="${AI_USAGE_KEY_ALIAS:-aiusage}"
KEY_PASS="${AI_USAGE_KEY_PASS:-aiusagewidget}"
DEFAULT_URL="${AI_USAGE_DEFAULT_URL:-http://100.x.y.z:8787}"

rm -rf "$BUILD_DIR"
mkdir -p "$GEN_DIR/dev/amenur/aiusagewidget" "$OBJ_DIR" "$DEX_DIR" "$DIST_DIR"

cat > "$GEN_DIR/dev/amenur/aiusagewidget/BuildConfig.java" <<EOF
package dev.amenur.aiusagewidget;

public final class BuildConfig {
    public static final String DEFAULT_SERVER_URL = "$DEFAULT_URL";
    private BuildConfig() {}
}
EOF

if [[ ! -f "$KEYSTORE" ]]; then
  keytool -genkeypair -v \
    -keystore "$KEYSTORE" \
    -storepass "$KEY_PASS" \
    -keypass "$KEY_PASS" \
    -alias "$KEY_ALIAS" \
    -keyalg RSA \
    -keysize 2048 \
    -validity 10000 \
    -dname "CN=AI Usage Widget, O=Local, C=ES" >/dev/null 2>&1
fi

echo "[1/5] Compiling resources with aapt2..."
"$AAPT2" compile --dir "$ROOT/res" -o "$BUILD_DIR/res.zip"

echo "[2/5] Linking resources & generating R.java..."
"$AAPT2" link \
  -o "$BUILD_DIR/unaligned.apk" \
  -I "$PLATFORM_JAR" \
  --manifest "$ROOT/AndroidManifest.xml" \
  --java "$GEN_DIR" \
  "$BUILD_DIR/res.zip"

echo "[3/5] Compiling Java sources..."
mapfile -t JAVA_FILES < <(find "$ROOT/src" "$GEN_DIR" -name '*.java')
javac --release 11 \
  -classpath "$PLATFORM_JAR" \
  -d "$OBJ_DIR" \
  "${JAVA_FILES[@]}"

echo "[4/5] Converting bytecode to DEX with d8..."
mapfile -t CLASS_FILES < <(find "$OBJ_DIR" -name '*.class')
"$D8" --min-api 26 --lib "$PLATFORM_JAR" --output "$DEX_DIR" "${CLASS_FILES[@]}"

echo "[5/5] Packaging, aligning, and signing APK..."
(cd "$DEX_DIR" && zip -q "$BUILD_DIR/unaligned.apk" classes.dex)
"$ZIPALIGN" -f -p 4 "$BUILD_DIR/unaligned.apk" "$BUILD_DIR/aligned.apk"
"$APKSIGNER" sign \
  --ks "$KEYSTORE" \
  --ks-key-alias "$KEY_ALIAS" \
  --ks-pass "pass:$KEY_PASS" \
  --key-pass "pass:$KEY_PASS" \
  --out "$DIST_DIR/ai-usage-widget.apk" \
  "$BUILD_DIR/aligned.apk"

"$APKSIGNER" verify --verbose "$DIST_DIR/ai-usage-widget.apk"
ls -lh "$DIST_DIR/ai-usage-widget.apk"
