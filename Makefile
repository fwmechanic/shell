prefix ?= $(HOME)/.local/shell

.PHONY: check install uninstall verify
check:
	prlimit --as=4294967296 --core=0 python3 -B -m unittest discover

install uninstall verify:
	python3 -I install_shell.py $@ "$(prefix)"
