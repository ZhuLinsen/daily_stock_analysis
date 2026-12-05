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
  version|check-latest|latest|all) ;;
  *)
    echo "Unsupported mode: $mode (expected: version, check-latest, latest, or all)" >&2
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

if [[ "$mode" == "check-latest" ]]; then
  summary=${GITHUB_STEP_SUMMARY:-/dev/stderr}
else
  summary=${GITHUB_STEP_SUMMARY:-/dev/stdout}
fi

previous=()
attempted=()
higher_tags=()
target_tag=$tag
target_digests=("${digests[@]}")
already_active=false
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

collect_higher_tags() {
  local raw_list=""
  if [[ -n "${RELEASE_STABLE_TAGS:-}" ]]; then
    raw_list+="${RELEASE_STABLE_TAGS}"$'\n'
  fi
  if [[ -n "${RELEASE_HIGHEST_STABLE_TAG:-}" ]]; then
    raw_list+="${RELEASE_HIGHEST_STABLE_TAG}"$'\n'
  fi
  if [[ -z "$raw_list" ]]; then
    return 0
  fi
  local normalized
  normalized=$(printf '%s' "$raw_list" | tr ',\r\n\t' '    ')
  local tokens=()
  IFS=' ' read -r -a tokens <<< "$normalized"
  local token existing duplicate i j tmp
  if (( ${#tokens[@]} > 0 )); then
    for token in "${tokens[@]}"; do
      [[ -n "$token" ]] || continue
      [[ "$token" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
      if ! semver_gt "$token" "$tag"; then
        continue
      fi
      duplicate=false
      if (( ${#higher_tags[@]} > 0 )); then
        for existing in "${higher_tags[@]}"; do
          if [[ "$existing" == "$token" ]]; then
            duplicate=true
            break
          fi
        done
      fi
      if [[ "$duplicate" == "false" ]]; then
        higher_tags+=("$token")
      fi
    done
  fi
  for (( i = 1; i < ${#higher_tags[@]}; i++ )); do
    tmp=${higher_tags[i]}
    j=$(( i - 1 ))
    while (( j >= 0 )) && semver_gt "$tmp" "${higher_tags[j]}"; do
      higher_tags[j + 1]=${higher_tags[j]}
      j=$(( j - 1 ))
    done
    higher_tags[j + 1]=$tmp
  done
}

resolve_latest_target() {
  target_tag=$tag
  target_digests=("${digests[@]}")
  if (( ${#higher_tags[@]} == 0 )); then
    return 0
  fi
  local candidate repo cand_digest candidate_ready i
  local candidate_digests=()
  for candidate in "${higher_tags[@]}"; do
    candidate_digests=()
    candidate_ready=true
    for i in "${!repos[@]}"; do
      repo=${repos[i]}
      if cand_digest=$(inspect_digest "$repo:$candidate" 2>&1); then
        if [[ ! "$cand_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
          printf -- '- `%s:%s`: unexpected digest format `%s` while checking newer stable release. Aborting `latest` promotion.\n' \
            "$repo" "$candidate" "${cand_digest//$'\n'/ }" >> "$summary"
          printf 'Invalid digest for %s:%s: %s\n' "$repo" "$candidate" "$cand_digest" >&2
          return 1
        fi
        candidate_digests+=("$cand_digest")
      elif is_not_found_error "$cand_digest"; then
        printf -- '- Ignoring newer stable release `%s`: no published image found at `%s:%s`.\n' \
          "$candidate" "$repo" "$candidate" >> "$summary"
        candidate_ready=false
        break
      else
        printf -- '- `%s:%s`: failed to inspect newer stable release (%s). Aborting `latest` promotion to avoid downgrading `latest`.\n' \
          "$repo" "$candidate" "${cand_digest//$'\n'/ }" >> "$summary"
        printf '%s\n' "$cand_digest" >&2
        return 1
      fi
    done
    if [[ "$candidate_ready" == "true" ]]; then
      target_tag=$candidate
      target_digests=("${candidate_digests[@]}")
      return 0
    fi
  done
}

inspect_current_latest() {
  already_active=true
  local i repo digest old
  for i in "${!repos[@]}"; do
    repo=${repos[i]}
    digest=${target_digests[i]}
    if old=$(inspect_digest "$repo:latest" 2>&1); then
      [[ "$old" =~ ^sha256:[0-9a-f]{64}$ ]]
      previous[i]=$old
      if [[ "$old" != "$digest" ]]; then
        already_active=false
      fi
    elif is_not_found_error "$old"; then
      previous[i]=''
      already_active=false
    else
      printf -- '- `%s:latest`: failed to inspect previous `latest` (%s). Aborting `latest` promotion; version tags remain intact and manual check is required.\n' \
        "$repo" "${old//$'\n'/ }" >> "$summary"
      printf '%s\n' "$old" >&2
      return 1
    fi
  done
}

recover_latest() {
  local rc=$?
  if (( rc == 0 )); then
    return
  fi
  set +e
  if [[ "$phase" == "check-latest" ]]; then
    return
  fi
  if [[ "$phase" == "version" ]]; then
    printf '\nDocker version tag promotion failed for `%s`. Inspect version tags and digests in each enabled registry before rerunning this release.\n' "$tag" >> "$summary"
    return
  fi
  printf '\nDocker `latest` promotion failed for `%s`. Version tags remain published; review per-registry `latest` recovery results below.\n' "$target_tag" >> "$summary"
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
    if [[ "$current" == "${target_digests[i]}" && "$current" != "${previous[i]}" ]]; then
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
        "$repo" "$current" "${target_digests[i]}" >> "$summary"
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

if [[ "$mode" == "check-latest" ]]; then
  phase="check-latest"
  collect_higher_tags
  resolve_latest_target
  if [[ "$target_tag" != "$tag" ]]; then
    inspect_current_latest
    if [[ "$already_active" == "true" ]]; then
      printf '\nSkipped `latest` queue for `%s`: newer image-ready stable release `%s` is already active on `latest`.\n' \
        "$tag" "$target_tag" >> "$summary"
      printf 'should_promote_latest=false\n'
      exit 0
    fi
    printf '\nQueuing `latest` promotion for `%s`: newer image-ready stable release `%s` is not yet active on `latest`.\n' \
      "$tag" "$target_tag" >> "$summary"
  fi
  printf 'should_promote_latest=true\n'
  exit 0
fi

phase="latest"
printf '\n### Docker latest promotion for %s\n\n' "$tag" >> "$summary"
collect_higher_tags
resolve_latest_target

for i in "${!repos[@]}"; do
  repo=${repos[i]}
  digest=${target_digests[i]}
  [[ "$(inspect_digest "$repo@$digest")" == "$digest" ]]
  [[ "$(inspect_digest "$repo:$target_tag")" == "$digest" ]]
done

inspect_current_latest

if [[ "$target_tag" != "$tag" && "$already_active" == "true" ]]; then
  printf -- '- Skipped `latest` promotion for `%s`: newer image-ready stable release `%s` is already active on `latest`. Version tags remain unchanged.\n' \
    "$tag" "$target_tag" >> "$summary"
  exit 0
fi

if [[ "$target_tag" != "$tag" ]]; then
  printf -- '- Newer image-ready stable release `%s` is not yet active on `latest`; converging `latest` to `%s` instead of `%s`.\n' \
    "$target_tag" "$target_tag" "$tag" >> "$summary"
fi

for i in "${!repos[@]}"; do
  repo=${repos[i]}
  if [[ -n "${previous[i]:-}" ]]; then
    printf -- '- `%s` previous latest `%s`. Restore with `docker buildx imagetools create --prefer-index=false -t %s:latest %s@%s`.\n' \
      "$repo" "${previous[i]}" "$repo" "$repo" "${previous[i]}" >> "$summary"
  else
    printf -- '- `%s` has no previous latest.\n' "$repo" >> "$summary"
  fi
done

for i in "${!repos[@]}"; do
  attempted+=("$i")
  promote "${repos[i]}" "${target_digests[i]}" latest
done
if [[ "$target_tag" != "$tag" ]]; then
  printf '\nConverged `latest` in all enabled registries to `%s` (triggered by `%s`).\n' "$target_tag" "$tag" >> "$summary"
else
  printf '\nPromoted `latest` in all enabled registries for `%s`.\n' "$tag" >> "$summary"
fi
