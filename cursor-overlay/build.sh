#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ECJ_JAR=/usr/share/java/eclipse-jdt-core-compiler-batch.jar
ANDROID_JAR=/usr/share/java/com.android.android-23.jar
APKSIG_JAR=/usr/share/java/apksig.jar

WORK="$DIR/build"
rm -rf "$WORK"
mkdir -p "$WORK/classes" "$WORK/dex" "$WORK/signer"

# 1. Compile CursorService.java -> .class -> classes.dex
java -cp "$ECJ_JAR" org.eclipse.jdt.internal.compiler.batch.Main \
  -1.7 -bootclasspath "$ANDROID_JAR" -d "$WORK/classes" \
  "$DIR/src/com/gpbridge/cursor/CursorService.java"

dalvik-exchange --dex --output="$WORK/dex/classes.dex" "$WORK/classes"

# 2. Package unsigned APK with aapt
aapt package -f -M "$DIR/AndroidManifest.xml" -I "$ANDROID_JAR" -F "$WORK/unsigned.apk"
(cd "$WORK/dex" && aapt add "$WORK/unsigned.apk" classes.dex >/dev/null)

# 3. Zipalign
zipalign -f -p 4 "$WORK/unsigned.apk" "$WORK/aligned.apk"

# 4. Generate persistent debug keystore if missing
KEYSTORE="$DIR/debug.keystore"
if [ ! -f "$KEYSTORE" ]; then
  keytool -genkeypair -v -keystore "$KEYSTORE" -storepass android -keypass android \
    -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=Android Debug,O=GPBridge,C=US" >/dev/null 2>&1
fi

# 5. Sign APK (v1 + v2 + v3) directly using libapksig-java (no GUI/JDK deps)
cat > "$WORK/signer/SignApk.java" <<'EOF'
import com.android.apksig.ApkSigner;
import java.io.File;
import java.io.FileInputStream;
import java.security.KeyStore;
import java.security.PrivateKey;
import java.security.cert.Certificate;
import java.security.cert.X509Certificate;
import java.util.Collections;

public class SignApk {
    public static void main(String[] args) throws Exception {
        File inApk = new File(args[0]);
        File outApk = new File(args[1]);
        File ksFile = new File(args[2]);
        char[] pass = "android".toCharArray();

        KeyStore ks = KeyStore.getInstance("JKS");
        FileInputStream fis = new FileInputStream(ksFile);
        try {
            ks.load(fis, pass);
        } finally {
            fis.close();
        }
        PrivateKey key = (PrivateKey) ks.getKey("androiddebugkey", pass);
        Certificate cert = ks.getCertificate("androiddebugkey");
        ApkSigner.SignerConfig signer = new ApkSigner.SignerConfig.Builder(
                "CERT", key, Collections.singletonList((X509Certificate) cert)).build();

        new ApkSigner.Builder(Collections.singletonList(signer))
                .setInputApk(inApk)
                .setOutputApk(outApk)
                .setV1SigningEnabled(true)
                .setV2SigningEnabled(true)
                .setV3SigningEnabled(true)
                .build()
                .sign();
    }
}
EOF

java -cp "$ECJ_JAR" org.eclipse.jdt.internal.compiler.batch.Main \
  -1.8 -cp "$APKSIG_JAR" -d "$WORK/signer" "$WORK/signer/SignApk.java"
java -cp "$APKSIG_JAR:$WORK/signer" SignApk \
  "$WORK/aligned.apk" "$DIR/CursorOverlay.apk" "$KEYSTORE"

rm -rf "$WORK"
ls -lh "$DIR/CursorOverlay.apk"
