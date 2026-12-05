#!/usr/bin/env bash
set -euo pipefail

mode=${PROMOTE_MODE:-all}
while (( $# > 0 )); do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || { echo "Missing value for --mode" >&2; exit 2; }
      mode=$2
      shift 2
      ;;
    --mode=*)
      mode=${1#--mode=}
      shift
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

case "$mode" in
  version|latest|all) ;;
  *)
    echo "Unsupported mode: $mode (expected: version, latest, or all)" >&2
    exit 2
    ;;
esac

repos=("${RELEASE_GHCR_REPO:?}")
digests=("${RELEASE_GHCR_DIGEST:?}")
if [[ -n "${RELEASE_DOCKERHUB_REPO:-}" ]]; then
  repos+=("$RELEASE_DOCKERHUB_REPO")
  digests+=("${RELEASE_DOCKERHUB_DIGEST:?}")
fi
tag=${RELEASE_TAG:?}
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
highest_tag=${RELEASE_HIGHEST_STABLE_TAG:-}
if [[ -n "$highest_tag" ]]; then
  [[ "$highest_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
fi
summary=${GITHUB_STEP_SUMMARY:-/dev/stdout}
previous=()
attempted=()
phase="init"

semver_gt() {
  local a=${1#v} b=${2#v}
  local a1 a2 a3 b1 b2 b3
  IFS=. read -r a1 a2 a3 <<< "$a"
  IFS=. read -r b1 b2 b3 <<< "$b"
  (( 10#$a1 > 10#$b1 )) && return 0
  (( 10#$a1 < 10#$b1 )) && return 1
  (( 10#$a2 > 10#$b2 )) && return 0
  (( 10#$a2 < 10#$b2 )) && return 1
  (( 10#$a3 > 10#$b3 ))
}

is_not_found_error() {
  local lower
  lower=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  [[ "$lower" =~ ((^|[^[:alnum:]])404([^[:alnum:]]|$)|not[[:space:]]found|manifest[[:space:]_]unknown|name[[:space:]_]unknown) ]]
}

inspect_digest() {
  local raw
  raw=$(docker buildx imagetools inspect "$1" --format '{{json .Manifest.Digest}}') || return $?
  raw=${raw//$'\r'/}
  printf '%s\n' "${raw//\"/}"
}

promote() {
  local repo=$1 digest=$2 ref=$3
  docker buildx imagetools create --prefer-index=false -t "${repo}:${ref}" "${repo}@${digest}"
  [[ "$(inspect_digest "${repo}:${ref}")" == "$digest" ]]
}

recover_latest() {
  local rc=$?
  if (( rc == 0 )); then
    return
  fi
  set +e
  if [[ "$phase" == "version" ]]; then
    printf '\nDocker version tag promotion failed for `%s`. Inspect version tags and digests in each enabled registry before rerunning this release.\n' "$tag" >> "$summary"
    return
  fi
  printf '\nDocker `latest` promotion failed for `%s`. Version tags remain published; review per-registry `latest` recovery results below.\n' "$tag" >> "$summary"
  if (( ${#attempted[@]} == 0 )); then
    printf -- '- No `latest` tag was modified before failure.\n' >> "$summary"
    return
  fi
  local i repo current
  for i in "${attempted[@]}"; do
    repo=${repos[i]}
    if [[ -z "${previous[i]:-}" ]]; then
      printf -- '- `%s:latest`: skipped restore (first release; no previous `latest` digest existed — manual check required).\n' "$repo" >> "$summary"
      continue
    fi
    if ! current=$(inspect_digest "$repo:latest" 2>&1); then
      printf -- '- `%s:latest`: **manual check required** — failed to inspect current `latest` during rollback (%s). Verify and restore manually if needed: `docker buildx imagetools create --prefer-index=false -t %s:latest %s@%s`.\n' \
        "$repo" "${current//$'\n'/ }" "$repo" "$repo" "${previous[i]}" >> "$summary"
      continue
    fi
    if [[ "$current" == "${digests[i]}" && "$current" != "${previous[i]}" ]]; then
      if promote "$repo" "${previous[i]}" latest; then
        printf -- '- `%s:latest`: Restored to `%s`.\n' "$repo" "${previous[i]}" >> "$summary"
      else
        printf -- '- `%s:latest`: **manual check required** — could not restore `latest` to `%s`. Use the recorded rollback command.\n' \
          "$repo" "${previous[i]}" >> "$summary"
      fi
    elif [[ "$current" == "${previous[i]}" ]]; then
      printf -- '- `%s:latest`: skipped restore (already at previous digest `%s`).\n' "$repo" "${previous[i]}" >> "$summary"
    else
      printf -- '- `%s:latest`: skipped restore (currently points to `%s`, not `%s`; manual check recommended).\n' \
        "$repo" "$current" "${digests[i]}" >> "$summary"
    fi
  done
}
trap recover_latest EXIT

for i in "${!repos[@]}"; do
  [[ "${digests[i]}" =~ ^sha256:[0-9a-f]{64}$ ]]
done

if [[ "$mode" == "version" || "$mode" == "all" ]]; then
  phase="version"
  printf '### Docker version tag promotion for %s\n\n' "$tag" >> "$summary"
  for i in "${!repos[@]}"; do
    repo=${repos[i]}
    digest=${digests[i]}
    [[ "$(inspect_digest "$repo@$digest")" == "$digest" ]]
    promote "$repo" "$digest" "$tag"
    printf -- '- `%s:%s` verified at `%s`.\n' "$repo" "$tag" "$digest" >> "$summary"
  done
  if [[ "$mode" == "version" ]]; then
    printf '\nPromoted version tag `%s` in all enabled registries.\n' "$tag" >> "$summary"
    exit 0
  fi
fi

phase="latest"
printf '\n### Docker latest promotion for %s\n\n' "$tag" >> "$summary"
if [[ -n "$highest_tag" ]] && semver_gt "$highest_tag" "$tag"; then
  printf -- '- Skipped `latest` promotion for `%s`: newer stable release `%s` already exists. Version tags remain unchanged.\n' \
    "$tag" "$highest_tag" >> "$summary"
  exit 0
fi

for i in "${!repos[@]}"; do
  repo=${repos[i]}
  digest=${digests[i]}
  [[ "$(inspect_digest "$repo@$digest")" == "$digest" ]]
  [[ "$(inspect_digest "$repo:$tag")" == "$digest" ]]
  if old=$(inspect_digest "$repo:latest" 2>&1); then
    [[ "$old" =~ ^sha256:[0-9a-f]{64}$ ]]
    previous[i]=$old
    printf -- '- `%s` previous latest `%s`. Restore with `docker buildx imagetools create --prefer-index=false -t %s:latest %s@%s`.\n' \
      "$repo" "$old" "$repo" "$repo" "$old" >> "$summary"
  elif is_not_found_error "$old"; then
    previous[i]=''
    printf -- '- `%s` has no previous latest.\n' "$repo" >> "$summary"
  else
    printf -- '- `%s:latest`: failed to inspect previous `latest` (%s). Aborting `latest` promotion; version tags remain intact and manual check is required.\n' \
      "$repo" "${old//$'\n'/ }" >> "$summary"
    printf '%s\n' "$old" >&2
    exit 1
  fi
done

for i in "${!repos[@]}"; do
  attempted+=("$i")
  promote "${repos[i]}" "${digests[i]}" latest
done
printf '\nPromoted `latest` in all enabled registries for `%s`.\n' "$tag" >> "$summary"
