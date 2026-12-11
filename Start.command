#!/bin/zsh
# Opens the Snapchat Memories Importer window using the snapchat-memories conda environment.
cd "${0:A:h}" || exit 1

candidates=()
if command -v conda >/dev/null 2>&1; then
  candidates+=("$(conda info --base 2>/dev/null)")
fi
[[ -n "$CONDA_EXE" ]] && candidates+=("${CONDA_EXE:h:h}")
candidates+=(~/miniforge3 ~/miniconda3 ~/anaconda3 /opt/miniforge3 /opt/miniconda3 /opt/anaconda3
             /opt/homebrew/Caskroom/miniforge/base /opt/homebrew/Caskroom/miniconda/base)

for base in $candidates; do
  python="$base/envs/snapchat-memories/bin/python"
  if [[ -x "$python" ]]; then
    exec "$python" snapchat_memories_gui.py
  fi
done

echo "Couldn't find the snapchat-memories conda environment."
echo "Follow the setup steps in README.md, then try again."
read -k 1 "?Press any key to close."
