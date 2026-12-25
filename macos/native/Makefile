# make               -> build/mlpd (the coordinator) and build/mlp-run (the waiting half of `mlp run`)
# make app           -> build/ML Progress.app (the menu bar app)
# make helpers       -> build/sleepwatch and build/fanwatch (needed only by the Python coordinator)
# make install-check -> which file goes where, and whether it is built
# make test          -> tests/all.py (about 5 cores for 7 minutes); ONLY="name ..." for some of them
# make missing       -> functions of core.h that are still stubs
# B=<folder>: another output folder. The Command Line Tools (xcode-select --install) are enough.
CXX = clang++
CXXFLAGS = -std=c++20 -Os -ffp-contract=off -fno-rtti -fvisibility=hidden -ffunction-sections -Wall -Wno-misleading-indentation -Wno-unused-function
LDFLAGS = -Wl,-dead_strip -lsqlite3
B ?= build
SRC = $(wildcard src/*.cpp)
OBJ = $(SRC:src/%.cpp=$(B)/%.o)
PY = ../../venv/bin/python
all: $(B)/mlpd $(B)/mlp-run
$(B)/mlpd: $(OBJ)
	$(CXX) -o $@ $(OBJ) $(LDFLAGS)
$(B)/%.o: src/%.cpp $(wildcard src/*.h) src/schema.inc
	@mkdir -p $(B)
	$(CXX) $(CXXFLAGS) -c $< -o $@
$(B)/mlp-run: run/mlp-run.c run/build.sh
	B="$(B)" sh run/build.sh
app:
	@mkdir -p $(B)
	sh ../menubar/build.sh "$(abspath $(B))"
helpers: $(B)/sleepwatch $(B)/fanwatch
$(B)/%watch: ../sleepwatch/%watch.swift
	@mkdir -p $(B)
	swiftc -O -o $@ $<
install-check:
	@show() { if [ -e "$(B)/$$1" ] || [ -e "$$1" ]; then s="ready    "; else s="NOT BUILT"; fi; printf '%s  %-46s -> %s\n' "$$s" "$$1" "$$2"; }; \
	show mlpd "<base>/native/mlpd"; show mlp-run "<base>/bin/mlp-run (beside mlp)"; \
	show launchd/com.mlprogress.coordinator.plist "~/Library/LaunchAgents/ (fill in @BASE@ and @HOME@)"; \
	show "ML Progress.app" "/Applications or ~/Applications (optional)"; \
	show sleepwatch "<base>/sleepwatch/sleepwatch (Python coordinator only)"; show fanwatch "<base>/sleepwatch/fanwatch (Python coordinator only)"; \
	echo "<base> is ~/.ml-progress"
test: all
	$(PY) tests/all.py $(ONLY)
missing: $(OBJ)
	@python3 tests/missing.py $(B)
clean:
	rm -rf "$(B)"
.PHONY: all app helpers install-check test missing clean
