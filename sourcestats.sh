#!/usr/bin/env bash

# shellcheck enable=require-variable-braces

# Format with: shfmt -i=2 -ci -w sourcestats.sh

set -euo pipefail

# Ensure required tools are installed
for tool in git rh; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "Error: ${tool} not found in PATH" >&2
    exit 1
  fi
done

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

# A shallow clone would silently cut the history short
if [[ "$(git rev-parse --is-shallow-repository)" == true ]]; then
  echo "Error: shallow clone, run git fetch --unshallow first" >&2
  exit 1
fi

# "count blob" lines, so each version of a hosts file is only counted once.
# The first line names the rh binary, a different rh starts over. The count
# comes first so a cut-off line ends up with a short blob id, which
# join_counts skips.
cache=$(git rev-parse --git-path sourcestats-cache)
rh_id="rh $(git hash-object --no-filters -- "$(command -v rh)")"
counts=""
if [[ -e "${cache}" ]]; then
  counts=$(<"${cache}")
fi
if [[ "${counts%%$'\n'*}" == "${rh_id}" ]]; then
  exec 3>>"${cache}"
else
  counts=""
  exec 3>"${cache}"
  echo "${rh_id}" >&3
fi

# Joins "blob date" versions ($3) with "count blob" counts ($2). "missing"
# prints the versions without a count, "rows" prints "date,count".
join_counts() {
  awk -v mode="$1" '
    FILENAME == ARGV[1] {
      if ($1 ~ /^[0-9]+$/ && $2 ~ /^[0-9a-f]+$/ && (length($2) == 40 || length($2) == 64)) n[$2] = $1
      next
    }
    NF != 2 { next }
    mode == "missing" && !($1 in n) && !seen[$1]++ { print }
    mode == "rows" {
      if (!($1 in n)) { print "Error: no count for " $1 | "cat >&2"; exit 1 }
      print $2 "," n[$1]
    }
  ' <(printf '%s\n' "$2") <(printf '%s\n' "$3")
}

# Every tracked hosts file
git ls-files 'alternates/*/hosts' 'data/*/hosts' 'extensions/*/hosts' |
  while IFS= read -r hosts; do
    folder=${hosts%/hosts}

    # "blob date" for every version of the hosts file, deletions left out
    versions=$(
      git log --reverse --format='%T %as' -- "${hosts}" |
        awk -v path="${hosts}" '{ print $1 ":" path, $2 }' |
        git cat-file --batch-check='%(objectname) %(rest)' |
        awk '$2 != "missing"'
    )

    new=""
    while read -r blob date; do
      # rh wants a path; keep it off the loop's stdin
      domains=$(rh -q -m <(git cat-file blob "${blob}") </dev/null)
      if [[ ! "${domains}" =~ ^[0-9]+$ ]]; then
        echo "Error: rh printed '${domains}' for ${hosts} at ${date}" >&2
        exit 1
      fi
      echo "${domains} ${blob}" >&3
      new+="${domains} ${blob}"$'\n'
      echo "${folder} ${date} ${domains}" >&2
    done < <(join_counts missing "${counts}" "${versions}")
    counts+=$'\n'"${new}"

    stats=$(join_counts rows "${counts}" "${versions}")
    if [[ -z "${stats}" ]]; then
      echo "Error: no commits for ${hosts}" >&2
      exit 1
    fi

    printf '%s\n' "${stats}" >"${folder}/stats.out"
  done
