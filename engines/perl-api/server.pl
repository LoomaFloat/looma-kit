#!/usr/bin/perl
# Служба со своим API на Perl: движок без окружения.
#
# Договор с площадкой не зависит от языка:
#   - слушать 127.0.0.1 на порту, который узел подставил в команду
#     (${LOOMA_SERVE_PORT} в looma-engine.yaml);
#   - отвечать на GET /health кодом 200 и {"status": "ok"}, когда служба готова.
# Всё остальное своё. Здесь один адрес: POST /wc считает строки, слова и знаки
# присланного текста, как wc.
#
# Только модули из perl-base: IO::Socket::INET и IO::Select. Их хватает и в
# программе узла, и в macOS, ставить ничего не нужно.
#
#   perl server.pl 8000
#   curl -X POST --data-binary 'раз два три' http://127.0.0.1:8000/wc

use strict;
use warnings;
use IO::Socket::INET;
use IO::Select;

my $port = shift @ARGV || $ENV{LOOMA_SERVE_PORT} || 8000;
my $model = $ENV{LOOMA_MODEL_ID} || 'perl-api';
# Предел тела запроса и время на один запрос.
my $max_body = 16 * 1024 * 1024;
my $timeout = 30;

$| = 1;
my $server = IO::Socket::INET->new(
    LocalAddr => '127.0.0.1', LocalPort => $port, Proto => 'tcp',
    Listen => 64, ReuseAddr => 1,
) or die "порт $port не занять: $!\n";
print "perl-api: слушаю 127.0.0.1:$port\n";

$SIG{TERM} = sub { exit 0 };
$SIG{PIPE} = 'IGNORE';

while (my $client = $server->accept) {
    eval { serve($client) };
    print "запрос не обработан: $@" if $@;
    close $client;
}

sub serve {
    my ($client) = @_;
    my $select = IO::Select->new($client);
    my $head = '';
    while ($head !~ /\r?\n\r?\n/) {
        return unless $select->can_read($timeout);
        my $got = sysread($client, my $chunk, 65536);
        return unless $got;
        $head .= $chunk;
        return answer($client, 431, { error => 'заголовки больше 64 КБ' })
            if length($head) > 65536;
    }
    my ($top, $body) = split /\r?\n\r?\n/, $head, 2;
    my ($request, @lines) = split /\r?\n/, $top;
    my ($method, $path) = split / /, $request;
    my %headers = map { /^([^:]+):\s*(.*)$/ ? (lc $1 => $2) : () } @lines;
    my $length = $headers{'content-length'} || 0;
    return answer($client, 413, { error => 'тело больше 16 МБ' }) if $length > $max_body;
    if (($headers{expect} || '') =~ /100-continue/i) {
        print {$client} "HTTP/1.1 100 Continue\r\n\r\n";
    }
    $body = '' unless defined $body;
    while (length($body) < $length) {
        return unless $select->can_read($timeout);
        my $got = sysread($client, my $chunk, 65536);
        return unless $got;
        $body .= $chunk;
    }
    $path =~ s/\?.*//;
    if ($method eq 'GET' && $path eq '/health') {
        return answer($client, 200, { status => 'ok' });
    }
    if ($method eq 'POST' && $path eq '/wc') {
        my $text = $body;
        # Знаки считаются по буквам, а не по байтам: тело читается как UTF-8.
        utf8::decode($text);
        my $lines = () = $text =~ /\n/g;
        my $words = () = $text =~ /\S+/g;
        return answer($client, 200, {
            model => $model, lines => $lines, words => $words,
            chars => length($text), bytes => length($body),
        });
    }
    return answer($client, 404, { error => "нет адреса $method $path; есть POST /wc" });
}

sub answer {
    my ($client, $status, $data) = @_;
    my %reason = (200 => 'OK', 404 => 'Not Found', 413 => 'Payload Too Large',
                  431 => 'Request Header Fields Too Large');
    my $json = to_json($data);
    print {$client} "HTTP/1.1 $status $reason{$status}\r\n",
        "Content-Type: application/json; charset=utf-8\r\n",
        'Content-Length: ' . length($json) . "\r\n",
        "Connection: close\r\n\r\n", $json;
    return;
}

# JSON без модулей: строки и целые числа, ключи по порядку.
sub to_json {
    my ($data) = @_;
    my @parts;
    for my $key (sort keys %$data) {
        my $value = $data->{$key};
        $value = quote($value) unless $value =~ /^-?\d+$/;
        push @parts, quote($key) . ': ' . $value;
    }
    return '{' . join(', ', @parts) . '}';
}

sub quote {
    my ($text) = @_;
    $text =~ s/(["\\])/\\$1/g;
    $text =~ s/\n/\\n/g;
    $text =~ s/([\x00-\x1f])/sprintf('\\u%04x', ord $1)/ge;
    return qq("$text");
}
