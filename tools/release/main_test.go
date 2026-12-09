package main

import (
	"archive/zip"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"
)

// A synthetic 4 MiB-layout cartridge. No game dump or SDK is needed.
func fixture() ([]byte, []byte, []byte) {
	rom := bytes.Repeat([]byte{0x74}, 512*1024)
	dsp := bytes.Repeat([]byte{0x35}, 8192)
	img := make([]byte, 1024)
	put := func(off int, v uint32) { binary.LittleEndian.PutUint32(img[off:], v) }
	put(0x20, 512)
	put(0x28, 0x02000000)
	put(0x2c, 256)
	put(0x30, 900)
	put(0x38, 0x02380000)
	put(0x3c, 64)
	put(0x40, 768)
	put(0x44, 39)
	put(0x48, 808)
	put(0x4c, 16)
	copy(img[512:], fmt.Sprintf("fat:/smk.sfc\x00%x", sha256.Sum256(rom)))
	records := []byte("testdata")
	sum := sha256.Sum256(records)
	copy(img[768:], fmt.Sprintf("\x08\x00\x00\x00\x00\x00\x01\x00\x13ir-%x.bin\x09pages.bin\x00", sum[:6]))
	put(808, 840)
	put(812, 848)
	put(816, 848)
	put(820, 897)
	copy(img[840:], records)
	copy(img[848:], "PGAR")
	put(852, 3)
	put(856, 1)
	for i := range 3 {
		put(864+i*8, uint32(40+i*4))
		put(868+i*8, 1)
	}
	return img, rom, dsp
}

func TestCartridge(t *testing.T) {
	img, rom, dsp := fixture()
	if err := verify(img, rom, dsp); err != nil {
		t.Fatal(err)
	}
	for _, offset := range []int{0x20, 0x28, 0x33, 0x38, 0x3c, 0x40, 0x44, 0x48, 0x4c, 512, 560, 777, 808, 812, 816, 820, 840, 848, 852, 856, 864, 868} {
		bad := bytes.Clone(img)
		bad[offset] ^= 0xff
		if verify(bad, rom, dsp) == nil {
			t.Fatalf("accepted damaged cartridge at %#x", offset)
		}
	}
	bad := bytes.Clone(img)
	copy(bad[610:], "fat:/dsp1.bin")
	if verify(bad, rom, dsp) == nil {
		t.Fatal("accepted external DSP requirement")
	}
	for _, suffix := range [][]byte{rom, dsp, dsp[6144:], dsp[:6144], []byte("snesds-m7.bin"), []byte("checkpoint.bin"), []byte("snesds-hw-trace.csv")} {
		if verify(append(bytes.Clone(img), suffix...), rom, dsp) == nil {
			t.Fatal("accepted a private or diagnostic build")
		}
	}
	if verify(img[:128], rom, dsp) == nil {
		t.Fatal("accepted truncated header")
	}
}

func TestRejectExtraNitroFSFiles(t *testing.T) {
	img, rom, dsp := fixture()
	binary.LittleEndian.PutUint32(img[0x4c:], 24)
	if verify(img, rom, dsp) == nil {
		t.Fatal("accepted a third NitroFS entry")
	}
}

func TestPlayerArchive(t *testing.T) {
	t.Chdir(t.TempDir())
	write := func(name string, data []byte) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(name), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(name, data, 0644); err != nil {
			t.Fatal(err)
		}
	}
	img, rom, dsp := fixture()
	for _, file := range files {
		write(file.source, []byte(file.name))
	}
	write("build/release/"+player, img)
	write("build/debug/"+player, append(bytes.Clone(img), rom...))
	write("build/"+player, []byte("stale player"))
	write("smk.sfc", rom)
	write("dsp1.bin", dsp)
	write("build/SMKDS.srm", []byte("private"))
	write("build/release/captures.img", rom)
	write("screenshots/unlisted.png", []byte("unused"))
	a, sums, err := pack(rom, dsp)
	if err != nil {
		t.Fatal(err)
	}
	b, _, err := pack(rom, dsp)
	if err != nil || !bytes.Equal(a, b) {
		t.Fatal("archive changed on second pass", err)
	}
	want := fmt.Sprintf("%x  %s\n%x  %s\n", sha256.Sum256(img), player, sha256.Sum256(a), bundle)
	if sums != want {
		t.Fatal(sums)
	}
	z, err := zip.NewReader(bytes.NewReader(a), int64(len(a)))
	if err != nil {
		t.Fatal(err)
	}
	if len(z.File) != len(files) {
		t.Fatal("unlisted archive entries")
	}
	for i, file := range z.File {
		if file.Name != files[i].name {
			t.Fatal(file.Name)
		}
		r, err := file.Open()
		if err != nil {
			t.Fatal(err)
		}
		data, err := io.ReadAll(r)
		r.Close()
		if err != nil || bytes.Contains(data, rom) || (file.Name == player && !bytes.Equal(data, img)) {
			t.Fatal(file.Name, err)
		}
	}
}
