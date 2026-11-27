"""Shared decoding of bounded React Flight model and UTF-8 text rows."""

from html.parser import HTMLParser
import json
import re

from .errors import ProviderSchemaChanged


class FlightText(str):
    """A literal UTF-8 text record, not an encoded model string."""


class _FlightParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.in_script = False
        self.script: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script = True
            self.script = []

    def handle_data(self, data):
        if self.in_script:
            self.script.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or not self.in_script:
            return
        self.in_script = False
        script = "".join(self.script)
        for match in re.finditer(r"self\.__next_f\.push\(\s*", script):
            try:
                value, end = json.JSONDecoder().raw_decode(script, match.end())
            except ValueError:
                raise ProviderSchemaChanged("Malformed library flight chunk") from None
            if not script[end:].lstrip().startswith(")"):
                raise ProviderSchemaChanged("Malformed library flight wrapper")
            if isinstance(value, list) and len(value) >= 2 and value[0] == 1:
                if not isinstance(value[1], str):
                    raise ProviderSchemaChanged("Invalid library flight chunk")
                self.chunks.append(value[1])


def decode_flight(html: str) -> dict[str, object]:
    """Decode bounded Flight model/text records without executing scripts."""
    parser = _FlightParser()
    parser.feed(html)
    parser.close()
    flight = "".join(parser.chunks).encode("utf-8")
    records: dict[str, object] = {}
    decoder = json.JSONDecoder()
    offset = 0
    while offset < len(flight):
        match = re.match(rb"([0-9a-f]*):", flight[offset:])
        if match is None:
            raise ProviderSchemaChanged("Invalid library record boundary")
        start = offset + match.end()
        # React Flight resource hints can omit the record ID. Other rows still
        # require an ID, including every model referenced by owned collections.
        if not match[1] and flight[start : start + 1] != b"H":
            raise ProviderSchemaChanged("Invalid library record boundary")
        if flight[start : start + 1] == b"T":
            header = re.match(rb"T([0-9a-f]+),", flight[start:])
            if header is None:
                raise ProviderSchemaChanged("Invalid library text record")
            text_start = start + header.end()
            offset = text_start + int(header[1], 16)
            if offset > len(flight):
                raise ProviderSchemaChanged("Incomplete library text record")
            try:
                text = flight[text_start:offset].decode("utf-8")
            except UnicodeError:
                raise ProviderSchemaChanged("Invalid library text record encoding") from None
            record_id = match[1].decode("ascii")
            if record_id in records and records[record_id] != text:
                raise ProviderSchemaChanged("Conflicting library model record")
            records[record_id] = FlightText(text)
            continue
        end = flight.find(b"\n", start)
        end = len(flight) if end < 0 else end
        try:
            payload = flight[start:end].decode("utf-8").rstrip("\r")
        except UnicodeError:
            raise ProviderSchemaChanged("Invalid library record encoding") from None
        offset = end + 1
        # Module, hint and error rows are not JSON model records.
        if not payload or payload[0] not in '[{"0123456789-tfn':
            continue
        try:
            value, consumed = decoder.raw_decode(payload)
        except ValueError:
            raise ProviderSchemaChanged("Malformed library model record") from None
        if consumed != len(payload):
            raise ProviderSchemaChanged("Invalid library model record boundary")
        record_id = match[1].decode("ascii")
        if record_id in records and records[record_id] != value:
            raise ProviderSchemaChanged("Conflicting library model record")
        records[record_id] = value
    return records
