# shellcheck shell=bash
# devkit shell library: the shared half of a project's helper CLI (like rb.sh).
#
#   source "$(dk shell path)"       # or a copy vendored into the repo
#
# A project script sets what it wants, then calls the functions below:
#
#   TOOL="rb"                                   # the command name shown in help
#   COMMANDS=(                                  # name | arguments | description;
#     "Develop"                                 # a line with no bars is a heading
#     "dev||Run the app locally"
#     "migrate|local|remote|Apply D1 migrations"
#   )
#   ASSUME_YES="${RB_YES:-}"                    # non-empty: confirm() says yes
#   ARGS_WIDTH=24                               # optional: wider arguments column in help
#
# Everything here is plain bash 4+. gum (https://github.com/charmbracelet/gum)
# is optional and only makes prompts and the menu nicer. NO_COLOR turns colour
# off (https://no-color.org/).
#
# Taken from rockybranches/rb-platform and rb-road-network scripts/rb.sh, which
# carried identical copies of this part.

export DEVKIT_SHELL_LIB_VERSION="0.4.1"
TOOL="${TOOL:-$(basename "${BASH_SOURCE[1]:-$0}")}"
ASSUME_YES="${ASSUME_YES:-}"
if [[ -z "${COMMANDS+x}" ]]; then COMMANDS=(); fi

# ---------------------------------------------------------------- output --

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
	BOLD=$'\e[1m' DIM=$'\e[2m' RESET=$'\e[0m'
	ORANGE=$'\e[38;5;208m' GREEN=$'\e[38;5;78m' RED=$'\e[38;5;203m'
	YELLOW=$'\e[38;5;221m' BLUE=$'\e[38;5;75m'
else
	BOLD="" DIM="" RESET="" ORANGE="" GREEN="" RED="" YELLOW="" BLUE=""
fi
# Not exported: commands the script runs would read them. gum takes each style
# flag from a bare variable of the same name, so an exported BOLD=$'\e[1m'
# makes `gum style` fail ("--bold: bool value must be true, 1, yes, ...").

have_gum() { command -v gum >/dev/null 2>&1; }
interactive() { [[ -t 0 && -t 1 ]]; }

step() { printf '\n%s▸ %s%s\n' "$BOLD$ORANGE" "$*" "$RESET"; }
ok() { printf '%s✓%s %s\n' "$GREEN" "$RESET" "$*"; }
warn() { printf '%s!%s %s\n' "$YELLOW" "$RESET" "$*" >&2; }
die() {
	printf '%s✗%s %s\n' "$RED" "$RESET" "$*" >&2
	exit 1
}

# Print a command, then run it.
run() {
	printf '%s$ %s%s\n' "$DIM" "$*" "$RESET"
	"$@"
}

# Ask before anything that changes something deployed. Without a terminal,
# only ASSUME_YES (set by --yes) says yes.
confirm() {
	[[ -n "$ASSUME_YES" ]] && return 0
	interactive || die "$1 Refusing without a terminal; pass --yes to go ahead."
	if have_gum; then
		gum confirm --default=false "$1"
	else
		local answer
		read -r -p "$1 [y/N] " answer
		[[ "$answer" == [yY]* ]]
	fi
}

# Take --yes / -y out of the arguments; what is left lands in ARGS.
parse_yes() {
	ARGS=()
	local arg
	for arg in "$@"; do
		case "$arg" in
		-y | --yes) ASSUME_YES=1 ;;
		*) ARGS+=("$arg") ;;
		esac
	done
}

# Fail with the install hint when a tool is missing.
need() {
	command -v "$1" >/dev/null 2>&1 || die "$1 is missing.${2:+ $2}"
}

# ------------------------------------------------------- help and menu --

banner() {
	local title="$1" tagline="${2:-}"
	if have_gum && [[ -n "$RESET" ]]; then
		gum style --border rounded --border-foreground 208 --padding "0 2" --margin "1 0 0 0" \
			"$BOLD$ORANGE$title$RESET" ${tagline:+"$DIM$tagline$RESET"}
	else
		printf '\n%s\n' "$title"
		[[ -n "$tagline" ]] && printf '%s\n' "$tagline"
		return 0
	fi
}

# The command list from COMMANDS, grouped under its headings. ARGS_WIDTH sets
# the width of the arguments column (default 16).
print_commands() {
	local entry name rest args desc
	for entry in "${COMMANDS[@]}"; do
		if [[ "$entry" != *"|"* ]]; then
			printf '\n %s%s%s\n' "$BOLD" "$entry" "$RESET"
			continue
		fi
		name="${entry%%|*}"
		rest="${entry#*|}"
		args="${rest%|*}"
		desc="${rest##*|}"
		printf '   %s%s %-9s%s%s%-*s%s %s\n' \
			"$ORANGE" "$TOOL" "$name" "$RESET" "$BLUE" "${ARGS_WIDTH:-16}" "$args" "$RESET" "$desc"
	done
}

# Pick a command from COMMANDS with gum and print its name. Works inside
# "$(pick_command)": gum draws on stderr, so only stdin and stderr need a terminal.
pick_command() {
	if ! have_gum || ! [[ -t 0 && -t 2 ]]; then die "The menu needs gum and a terminal. Try: $TOOL help"; fi
	local entry choices=()
	for entry in "${COMMANDS[@]}"; do
		[[ "$entry" == *"|"* ]] || continue
		choices+=("$(printf '%-12s %s' "${entry%%|*}" "${entry##*|}")")
	done
	local choice
	choice="$(gum choose --header "$TOOL" --height $((${#choices[@]} + 2)) "${choices[@]}")" || return 1
	printf '%s\n' "${choice%% *}"
}
