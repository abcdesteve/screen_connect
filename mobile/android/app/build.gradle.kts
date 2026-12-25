plugins {
    id("com.android.application")
    // Kotlin comes from Flutter's built-in Kotlin support (no KGP plugin needed).
    id("dev.flutter.flutter-gradle-plugin")
}

android {
    namespace = "com.screenconnect.client"
    compileSdk = 36
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    defaultConfig {
        applicationId = "com.screenconnect.client"
        minSdk = 24          // Android 7+ (HarmonyOS 4.2 = Android 12)
        targetSdk = flutter.targetSdkVersion
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    buildTypes {
        release {
            signingConfig = signingConfigs.getByName("debug")
        }
    }
}

kotlin {
    // builtInKotlin=false makes Flutter auto-apply KGP, whose default jvmTarget (21)
    // mismatches the Java target above. Pin Kotlin to 17 to satisfy AGP's consistency check.
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

flutter {
    // Flutter project root (pubspec.yaml + lib/) lives two levels up:
    // screen_connect/pubspec.yaml, android/app -> source = "../..".
    source = "../.."
}