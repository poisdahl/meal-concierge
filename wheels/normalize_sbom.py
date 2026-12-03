"""Give the Intel wheel's SBOM portable source references."""
import argparse
from base64 import urlsafe_b64encode
import csv
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wheel', type=Path)
    parser.add_argument('build_root', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    if args.destination.name != args.wheel.name:
        parser.error('the destination must keep the original wheel filename')

    if args.build_root != args.build_root.resolve():
        parser.error('use the canonical absolute build root')
    build_uri = (args.build_root.as_uri() + '/').encode()
    with ZipFile(args.wheel) as source:
        sbom, = (name for name in source.namelist() if name.endswith('/cryptography-rust.cyclonedx.json'))
        record, = (name for name in source.namelist() if name.endswith('.dist-info/RECORD'))
        original = source.read(sbom)
        normalized = original.replace(build_uri, b'file:///build/meal-concierge-intel/')
        if normalized == original:
            parser.error('the SBOM does not identify the specified build root')

        rows = list(csv.reader(StringIO(source.read(record).decode(), newline='')))
        entry, = (row for row in rows if row[0] == sbom)
        digest = urlsafe_b64encode(sha256(normalized).digest()).decode().rstrip('=')
        entry[1:] = [f'sha256={digest}', str(len(normalized))]
        updated_record = StringIO(newline='')
        csv.writer(updated_record, lineterminator='\n').writerows(rows)

        replacements = {sbom: normalized, record: updated_record.getvalue().encode()}
        with TemporaryDirectory(dir=args.destination.parent) as temporary:
            completed = Path(temporary) / args.destination.name
            with ZipFile(completed, 'x') as destination:
                for member in source.infolist():
                    data = replacements[member.filename] if member.filename in replacements else source.read(member)
                    destination.writestr(member, data)
            args.destination.hardlink_to(completed)


if __name__ == '__main__':
    main()
