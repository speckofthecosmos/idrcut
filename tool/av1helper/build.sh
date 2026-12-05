#!/bin/bash
# The AV1 mode's optional helper (README, AV1 mode, 'Helper build'): ONE libaom v3.12.1 clone with the patch stack
# in its order, then aomdec (decoder only) and aomenc (encoder only, the build phase's options) from it; aomenc is
# copied beside aomdec, where av1tiers.py looks for it.
#   aom-v3.12.1-repack.patch       aomdec: log, slot pictures and tile-data re-coder (RP_OUT / RP_CUT)  [tiers 1, 2]
#   aom-v3.12.1-repack-mvs.patch   aomdec: saved motion field dump (RP_MVS)                             [hidden-inter]
#   aom-v3.12.1-standin-enc.patch  aomenc: blocks forced to a given field (IDR_FIELD)                   [hidden-inter]
#   aom-v3.12.1-standin-seq.patch  aomenc: keeps the asked sequence-header tools under IDR_FIELD        [hidden-inter]
# Without RP_* / IDR_FIELD set both binaries behave as stock libaom v3.12.1.
# usage: build.sh DIR [make jobs, default 1]   (DIR empty or new; needs git, a C compiler and cmake: CMAKE=path)
# Prints the helper's path (DIR/build/aomdec) on stdout and the seconds and sizes on stderr.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
dir=$1; jobs=${2:-1}
CMAKE=${CMAKE:-cmake}
mkdir -p "$dir"; dir=$(cd "$dir" && pwd)
[ ! -e "$dir/aom" ] || { echo "build.sh: $dir/aom exists; give an empty directory" >&2; exit 2; }
t0=$(date +%s)
git clone -q --depth 1 --branch v3.12.1 https://aomedia.googlesource.com/aom "$dir/aom" >&2
for p in aom-v3.12.1-repack.patch aom-v3.12.1-repack-mvs.patch aom-v3.12.1-standin-enc.patch aom-v3.12.1-standin-seq.patch; do
  git -C "$dir/aom" apply "$here/$p" >&2
done
t1=$(date +%s)
mkdir -p "$dir/build" "$dir/build-enc"
(cd "$dir/build" && "$CMAKE" ../aom -DCMAKE_BUILD_TYPE=Release -DAOM_TARGET_CPU=generic -DCONFIG_AV1_ENCODER=0 \
   -DENABLE_TESTS=0 -DENABLE_DOCS=0 -DENABLE_TOOLS=0 -DCONFIG_MULTITHREAD=0 > cmake.log 2>&1 \
 && make -j"$jobs" aomdec > make.log 2>&1) >&2
t2=$(date +%s)
(cd "$dir/build-enc" && "$CMAKE" ../aom -DCMAKE_BUILD_TYPE=Release -DAOM_TARGET_CPU=generic -DCONFIG_AV1_ENCODER=1 \
   -DCONFIG_AV1_DECODER=0 -DENABLE_TESTS=0 -DENABLE_DOCS=0 -DENABLE_TOOLS=0 -DCONFIG_MULTITHREAD=0 > cmake.log 2>&1 \
 && make -j"$jobs" aomenc > make.log 2>&1 && cp aomenc ../build/aomenc) >&2
t3=$(date +%s)
echo "build.sh: clone+patches $((t1-t0)) s, aomdec $((t2-t1)) s, aomenc $((t3-t2)) s, total $((t3-t0)) s (make -j$jobs);" \
     "aomdec $(wc -c < "$dir/build/aomdec") B, aomenc $(wc -c < "$dir/build/aomenc") B" >&2
echo "$dir/build/aomdec"
