#!/usr/bin/env sh
# Checks out Spice86 at the commit Spice86.props pins, into a new or empty directory outside this
# repository, and prints the directory to pass as -p:Spice86Root.
#
#   sh packages/lift-checker/checkout-spice86.sh <directory>
set -eu
if [ "$#" -ne 1 ]; then
  echo "usage: checkout-spice86.sh <directory>" >&2
  exit 2
fi
props="$(dirname "$0")/Spice86.props"
repository=$(sed -n 's:.*<Spice86Repository>\(.*\)</Spice86Repository>.*:\1:p' "$props")
commit=$(sed -n 's:.*<Spice86Commit>\(.*\)</Spice86Commit>.*:\1:p' "$props")
if [ -z "$repository" ] || [ -z "$commit" ]; then
  echo "$props names no Spice86Repository or Spice86Commit" >&2
  exit 1
fi
mkdir -p "$1"
git -C "$1" init -q
git -C "$1" fetch -q --depth 1 "$repository" "$commit"
git -C "$1" checkout -q --detach FETCH_HEAD
echo "$1"
