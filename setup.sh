#!/usr/bin/env bash
set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

info()  { echo -e "${BLUE}[setup]${NC} $1"; }
ok()    { echo -e "${GREEN}[setup]${NC} $1"; }
warn()  { echo -e "${YELLOW}[setup]${NC} $1"; }
err()   { echo -e "${RED}[setup]${NC} $1"; }

step=0
total=7
next_step() { step=$((step + 1)); echo ""; info "[$step/$total] $1"; }

PROJECT_DIR="$(pwd)"
PROJECT_NAME="$(basename "$PROJECT_DIR")"

echo ""
echo -e "${BLUE}════════════════════════════════════════════════════════════${NC}"
echo -e "${BLUE}  Project Setup: ${GREEN}${PROJECT_NAME}${NC}"
echo -e "${BLUE}════════════════════════════════════════════════════════════${NC}"

next_step "Git initialization"
if [ -d .git ]; then
    ok "Git repo already initialized."
else
    git init -b main
    ok "Git repo initialized (branch: main)."
fi

next_step "Git hooks"
if [ -f .githooks/install.sh ]; then
    if bash .githooks/install.sh; then
        ok "Git hooks installed."
    else
        warn "Git hooks not installed — see the message above, then re-run bash .githooks/install.sh."
    fi
else
    warn "No .githooks/install.sh found — skipping."
fi

next_step "Dependencies"

if [ -f pyproject.toml ] || [ -f setup.py ] || [ -f setup.cfg ]; then
    if command -v uv &>/dev/null; then
        info "Python project detected. Setting up with uv..."
        uv sync --inexact 2>/dev/null && ok "Python deps installed (uv)." || warn "Python install failed; run manually."
    else
        warn "Python project detected but uv is required. Install: https://docs.astral.sh/uv/"
    fi
elif [ -d tests ] && find tests -maxdepth 2 -name '*.py' -print -quit 2>/dev/null | grep -q .; then
    warn "tests/*.py exists without pyproject.toml, setup.py, or setup.cfg; skipping .venv creation. Add a Python manifest or set include_python_tests: false in .copier-answers.yml so pre-push test-gate is not blocked."
fi

if [ -f package.json ]; then
    if command -v npm &>/dev/null; then
        info "Node.js project detected. Installing..."
        npm install --silent 2>/dev/null && ok "Node.js deps installed." || warn "npm install failed — run manually."
    else
        warn "package.json found but npm not available."
    fi
fi

if [ -f Cargo.toml ]; then
    if command -v cargo &>/dev/null; then
        info "Rust project detected. Building..."
        cargo build --workspace 2>/dev/null && ok "Rust built." || warn "cargo build failed — run manually."
    else
        warn "Cargo.toml found but cargo not available."
    fi
fi

if [ -f go.mod ]; then
    if command -v go &>/dev/null; then
        info "Go project detected. Downloading modules..."
        go mod download 2>/dev/null && ok "Go modules downloaded." || warn "go mod download failed — run manually."
    else
        warn "go.mod found but go not available."
    fi
fi

next_step "Environment"
if [ -f .env.example ] && [ ! -f .env ]; then
    cp .env.example .env
    ok "Created .env from .env.example."
else
    ok ".env already exists or no .env.example found."
fi



if command -v doppler &>/dev/null; then
    ok "Doppler found — secrets load from Doppler (project: your Doppler project, config: dev)."
    info "To add secrets: doppler secrets set KEY_NAME --project <your-project> --config dev"
else
    warn "Doppler not found. Install: brew install dopplerhq/cli/doppler"
    warn "Then run: doppler login && doppler secrets set KEY_NAME --project <your-project> --config dev"
fi




if command -v direnv &>/dev/null; then
    if [ -f .envrc ]; then
        direnv allow . 2>/dev/null && ok "direnv allowed." || warn "direnv allow failed — run 'direnv allow' manually."
    fi
else
    warn "direnv not installed — recommended for env management."
fi

next_step "GitHub repository (public)"
if ! command -v gh &>/dev/null; then
    err "gh CLI not found. Install: https://cli.github.com/"
else
    if gh repo create "$PROJECT_NAME" --public --source=. --remote=origin 2>/dev/null; then
        ok "GitHub repo created: $PROJECT_NAME (public)"
        if gh api -X PATCH "repos/{owner}/{repo}" -f squash_merge_commit_title=PR_TITLE -f squash_merge_commit_message=COMMIT_MESSAGES >/dev/null 2>&1; then
            ok "Squash merges take the PR title and the commit messages."
        else
            warn "Could not set the squash-merge defaults. Set them in the repository settings."
        fi
    else
        warn "Repo creation failed — it may already exist. Add remote manually."
    fi
fi

next_step "Initial commit"
if git log --oneline -1 &>/dev/null; then
    ok "Commits already exist — skipping initial commit."
else
    git add -A
    git commit -m "$(cat <<'COMMITEOF'
chore: initial project scaffold
COMMITEOF
)"
    ok "Initial commit created."
fi





next_step "Setup complete"
echo ""
echo -e "${GREEN}════════════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}  ✓ ${PROJECT_NAME} is ready${NC}"
echo -e "${GREEN}════════════════════════════════════════════════════════════${NC}"
