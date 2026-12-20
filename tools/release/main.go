// Command release packages only the external-ROM player and its documentation.
package main

import (
	"archive/zip"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"time"
)

const (
	releaseDir = "build/release"
	player     = "SMKDS.nds"
	bundle     = "SMKDS-v0.3.0.zip"
)

// The packaging ceiling is 24 KiB. The scene linker also checks each image
// against the actual slot capacity selected for this build.
func validPages(data []byte) bool {
	if len(data) < 16 || string(data[:4]) != "PGAR" {
		return false
	}
	le := binary.LittleEndian
	slots, pages := le.Uint32(data[4:]), le.Uint32(data[8:])
	if slots != 3 || pages == 0 || le.Uint32(data[12:]) != 0 || uint64(pages) > uint64(len(data)-16)/24 {
		return false
	}
	pos := 16 + 24*int(pages)
	for i := 16; i < 16+24*int(pages); i += 8 {
		pos = (pos + 3) &^ 3 // pack-pages aligns each image to a word
		offset, size := le.Uint32(data[i:]), le.Uint32(data[i+4:])
		if int(offset) != pos || size == 0 || size > 24*1024 || int(size) > len(data)-pos {
			return false
		}
		pos += int(size)
	}
	return pos == len(data)
}

func containsDump(data, rom, dsp []byte) bool {
	// The first 6 KiB are the DSP program. The last 2 KiB are the data
	// table the generator otherwise emits as a constant array.
	return bytes.Contains(data, rom) || bytes.Contains(data, dsp[:6144]) || bytes.Contains(data, dsp[6144:])
}

// The scene build needs two NitroFS files. Check the actual directory,
// not loader strings such as "rom.sfc" which are also in valid releases.
func verify(cart, rom, dsp []byte) error {
	if len(cart) < 512 || len(rom) != 512*1024 || len(dsp) != 8192 {
		return fmt.Errorf("incomplete cartridge, ROM or DSP-1 image")
	}
	word := func(i int) uint32 { return binary.LittleEndian.Uint32(cart[i:]) }
	span := func(offset, size uint32) []byte {
		end := uint64(offset) + uint64(size)
		if end > uint64(len(cart)) {
			return nil
		}
		return cart[offset:end]
	}
	if word(0x28) != 0x02000000 || word(0x38) != 0x02380000 ||
		word(0x2c) > 0x380000 || word(0x3c) > 0x80000 ||
		len(span(word(0x30), word(0x3c))) == 0 {
		return fmt.Errorf("expected the retail ARM9 and ARM7 layout")
	}
	fnt := span(word(0x40), word(0x44))
	fat := span(word(0x48), word(0x4c))
	if len(fat) != 16 || binary.LittleEndian.Uint32(fat[4:]) > binary.LittleEndian.Uint32(fat[8:]) {
		return fmt.Errorf("expected just the packed instructions and overlay archive, rebuild with make release")
	}
	asset := func(entry int) []byte {
		start := binary.LittleEndian.Uint32(fat[entry*8:])
		end := binary.LittleEndian.Uint32(fat[entry*8+4:])
		if end <= start {
			return nil
		}
		return span(start, end-start)
	}
	records, pages := asset(0), asset(1)
	sum := sha256.Sum256(records)
	want := fmt.Sprintf("\x08\x00\x00\x00\x00\x00\x01\x00\x13ir-%x.bin\x09pages.bin\x00", sum[:6])
	if len(records) == 0 || !bytes.Equal(fnt, []byte(want)) || !validPages(pages) {
		return fmt.Errorf("invalid SMKDS NitroFS directory, packed instructions or scene pages")
	}
	arm9 := span(word(0x20), word(0x2c))
	digest := fmt.Sprintf("%x", sha256.Sum256(rom))
	if !bytes.Contains(arm9, []byte("fat:/smk.sfc\x00")) || !bytes.Contains(arm9, []byte(digest)) {
		return fmt.Errorf("missing external ROM path or expected SHA-256")
	}
	if bytes.Contains(arm9, []byte("dsp1.bin")) {
		return fmt.Errorf("player should require only smk.sfc")
	}
	for _, marker := range []string{"snesds-m7.bin", "checkpoint.bin", "snesds-hw-trace.csv"} {
		if bytes.Contains(cart, []byte(marker)) {
			return fmt.Errorf("diagnostic build contains %s", marker)
		}
	}
	if containsDump(cart, rom, dsp) {
		return fmt.Errorf("cartridge contains a ROM or DSP-1 dump")
	}
	return nil
}

// Never walk the checkout or build directory. Either can contain game
// dumps, saves, emulator captures and private test cartridges.
var files = []struct{ name, source string }{
	{player, filepath.Join(releaseDir, player)},
	{"README.md", "README.md"},
	{"RELEASE.md", "RELEASE.md"},
	{"LICENSE", "LICENSE"},
	{"NOTICES.md", "NOTICES.md"},
	{"screenshots/title.png", "screenshots/title.png"},
	{"screenshots/drivers.png", "screenshots/drivers.png"},
	{"screenshots/race.png", "screenshots/race.png"},
	{"screenshots/both-screens.png", "screenshots/both-screens.png"},
	{"screenshots/options.png", "screenshots/options.png"},
	{"screenshots/single.png", "screenshots/single.png"},
	{"licenses/snesrecomp-go.txt", "snesrecomp-go/LICENSE"},
	{"licenses/snesrecomp-nds.txt", "snesrecomp-nds/LICENSE"},
	{"licenses/Snaggletooth.txt", "snesrecomp-go/runtime/licenses/Snaggletooth-LICENSE.txt"},
	{"licenses/BlocksDS-zlib.txt", "snesrecomp-nds/licenses/BlocksDS-zlib.txt"},
	{"licenses/MPL-2.0.txt", "snesrecomp-nds/licenses/MPL-2.0.txt"},
	{"licenses/libnds.txt", "licenses/libnds.txt"},
	{"licenses/FatFs.txt", "licenses/FatFs.txt"},
	{"licenses/COPYING.picolibc", "licenses/COPYING.picolibc"},
}

func pack(rom, dsp []byte) ([]byte, string, error) {
	if len(rom) != 512*1024 || len(dsp) != 8192 {
		return nil, "", fmt.Errorf("expected the 512 KiB ROM and 8 KiB DSP-1 image")
	}
	var out bytes.Buffer
	var sums string
	w := zip.NewWriter(&out)
	for _, f := range files {
		data, err := os.ReadFile(f.source)
		if err != nil {
			return nil, "", err
		}
		if len(data) == 0 || (f.name != player && containsDump(data, rom, dsp)) {
			return nil, "", fmt.Errorf("empty or ROM-bearing release file %s", f.name)
		}
		if f.name == player {
			if err := verify(data, rom, dsp); err != nil {
				return nil, "", err
			}
			sums = fmt.Sprintf("%x  %s\n", sha256.Sum256(data), player)
		}
		h := &zip.FileHeader{Name: f.name, Method: zip.Deflate, Modified: time.Date(1980, 1, 1, 0, 0, 0, 0, time.UTC)}
		h.SetMode(0644)
		dst, err := w.CreateHeader(h)
		if err != nil {
			return nil, "", err
		}
		if _, err := dst.Write(data); err != nil {
			return nil, "", err
		}
	}
	if err := w.Close(); err != nil {
		return nil, "", err
	}
	sums += fmt.Sprintf("%x  %s\n", sha256.Sum256(out.Bytes()), bundle)
	return out.Bytes(), sums, nil
}

// Replace a finished output without following any pre-existing symlink.
func publish(name string, data []byte) error {
	f, err := os.CreateTemp(releaseDir, ".release-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Chmod(0644)
	}
	if e := f.Close(); err == nil {
		err = e
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), filepath.Join(releaseDir, name))
}

func main() {
	log.SetFlags(0)
	if len(os.Args) != 3 {
		log.Fatal("usage: release smk.sfc dsp1.bin")
	}
	rom, err := os.ReadFile(os.Args[1])
	if err != nil {
		log.Fatal(err)
	}
	dsp, err := os.ReadFile(os.Args[2])
	if err != nil {
		log.Fatal(err)
	}
	data, sums, err := pack(rom, dsp)
	if err != nil {
		log.Fatal(err)
	}
	if err := publish(bundle, data); err != nil {
		log.Fatal(err)
	}
	if err := publish(player+".sha256", []byte(sums)); err != nil {
		log.Fatal(err)
	}
	fmt.Printf("Verified external-ROM release in %s/\n%s", releaseDir, sums)
}
