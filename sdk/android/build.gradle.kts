plugins {
    alias(libs.plugins.kotlin.jvm) apply false
    alias(libs.plugins.kotlin.serialization) apply false
    alias(libs.plugins.android.library) apply false
}

val publishGroup = (findProperty("group") as String?)
    ?.takeIf { it.isNotBlank() && it != "unspecified" && it != rootProject.name }
    ?: System.getenv("GROUP")?.takeIf { it.isNotBlank() }
    ?: "com.saasagent.sdk"
val publishVersion = (findProperty("version") as String?)
    ?.takeIf { it.isNotBlank() && it != "unspecified" }
    ?: System.getenv("VERSION")?.takeIf { it.isNotBlank() }
    ?: "0.1.0"

allprojects {
    group = publishGroup
    version = publishVersion
}
