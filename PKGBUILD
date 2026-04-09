# Maintainer: nanomad
pkgname=openbarracuda
pkgver=0.2.1
pkgrel=1
pkgdesc="Razer Barracuda headset daemon for Linux — battery, connection, PipeWire integration"
arch=('any')
license=('MIT')
depends=(
    'python'
    'python-dbus-next'
    'python-pulsectl'
    'wireplumber'
)
makedepends=(
    'python-build'
    'python-installer'
    'python-hatchling'
)
optdepends=(
    'python-textual: TUI monitor'
)
source=()
install=openbarracuda.install

build() {
    cd "$startdir"
    python -m build --wheel --no-isolation
}

package() {
    cd "$startdir"

    # Python package
    python -m installer --destdir="$pkgdir" dist/"$pkgname-$pkgver"-*.whl

    # udev rule
    install -Dm644 install_files/udev/69-openbarracuda.rules \
        "$pkgdir/etc/udev/rules.d/69-openbarracuda.rules"

    # WirePlumber config (device metadata + profile set)
    install -Dm644 install_files/wireplumber/50-openbarracuda.conf \
        "$pkgdir/etc/wireplumber/wireplumber.conf.d/50-openbarracuda.conf"
    install -Dm644 install_files/wireplumber/razer-barracuda.conf \
        "$pkgdir/usr/share/alsa-card-profile/mixer/profile-sets/razer-barracuda.conf"
    install -Dm644 install_files/wireplumber/razer-barracuda-output.conf \
        "$pkgdir/usr/share/alsa-card-profile/mixer/paths/razer-barracuda-output.conf"

    # systemd user service
    install -Dm644 install_files/systemd/openbarracuda.service \
        "$pkgdir/usr/lib/systemd/user/openbarracuda.service"
}
