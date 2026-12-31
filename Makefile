PREFIX ?= /usr
LIB := $(DESTDIR)$(PREFIX)/lib/robot-shell-images
UNITS := $(DESTDIR)$(PREFIX)/lib/systemd/system

.PHONY: check install
check:
	python3 -B -m unittest discover

install:
	install -Dm755 images.py boot.py -t "$(LIB)"
	install -Dm644 archive.py -t "$(LIB)"
	install -d "$(DESTDIR)$(PREFIX)/bin"
	ln -sfn ../lib/robot-shell-images/images.py "$(DESTDIR)$(PREFIX)/bin/robot-images"
	install -Dm644 init.conf "$(UNITS)/robot-waydroid-init.service.d/30-robot-images.conf"
	install -Dm644 require-init.conf "$(UNITS)/waydroid-container.service.d/30-robot-images.conf"
	install -Dm644 require-init.conf "$(UNITS)/robot-dm.service.d/30-robot-images.conf"
	install -Dm644 README.md "$(DESTDIR)$(PREFIX)/share/doc/robot-shell-images/README.md"
