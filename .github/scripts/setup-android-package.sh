#!/usr/bin/env bash
# Match the NDK and SDK pins used for the Android package.
set -euo pipefail

sdk=${ANDROID_HOME:?ANDROID_HOME must point to the hosted Android SDK}
environment=${GITHUB_ENV:?GITHUB_ENV is required}
export JAVA_HOME="${JAVA_HOME_17_X64:?The Android package needs JDK 17}"
export PATH="$JAVA_HOME/bin:$PATH"

ndk_revision=30.0.16248370
ndk="ndk/$ndk_revision"
components=("$ndk" platforms/android-37.0 build-tools/36.0.0)
sdkmanager="$sdk/cmdline-tools/latest/bin/sdkmanager"
if [[ ! -x "$sdkmanager" ]]; then
    for candidate in "$sdk"/cmdline-tools/*/bin/sdkmanager; do
        if [[ -x "$candidate" ]]; then
            sdkmanager="$candidate"
            break
        fi
    done
fi
if [[ ! -x "$sdkmanager" ]]; then
    printf '::error::No executable sdkmanager under %s/cmdline-tools/*/bin. Check the hosted Android image.\n' "$sdk" >&2
    exit 1
fi
printf 'Android SDK manager: %s\n' "$sdkmanager"

installed() {
    [[ -d "$sdk/$1" ]] || return 1
    if [[ "$1" == "$ndk" ]]; then
        awk -F '[[:space:]]*=[[:space:]]*' -v revision="$ndk_revision" '
            $1 == "Pkg.Revision" && $2 == revision { found = 1 }
            END { exit !found }
        ' "$sdk/$ndk/source.properties"
    fi
}

missing=()
for component in "${components[@]}"; do
    if ! installed "$component"; then
        missing+=("${component/\//;}")
    fi
done
if ((${#missing[@]})); then
    printf 'Installing Android SDK packages: %s\n' "${missing[*]}"
    started=$SECONDS
    "$sdkmanager" --sdk_root="$sdk" --licenses < <(yes)
    "$sdkmanager" --sdk_root="$sdk" --install "${missing[@]}" < <(yes)
    printf 'Android SDK install completed in %ss\n' "$((SECONDS - started))"
else
    printf 'Reusing all three Android SDK packages, including NDK %s\n' "$ndk_revision"
fi
for component in "${components[@]}"; do
    if ! installed "$component"; then
        printf '::error::Missing or invalid Android SDK component: %s/%s\n' "$sdk" "$component" >&2
        exit 1
    fi
done

cargo_ndk_version=4.1.2
cargo_tools=$(cargo install --list)
if command -v cargo-ndk >/dev/null &&
    grep -Fxq "cargo-ndk v$cargo_ndk_version:" <<< "$cargo_tools"; then
    printf 'Reusing cargo-ndk %s\n' "$cargo_ndk_version"
else
    started=$SECONDS
    cargo install cargo-ndk --version "$cargo_ndk_version" --locked
    printf 'cargo-ndk install completed in %ss\n' "$((SECONDS - started))"
fi

printf 'ANDROID_NDK_HOME=%s/%s\nJAVA_HOME=%s\n' "$sdk" "$ndk" "$JAVA_HOME" >> "$environment"
