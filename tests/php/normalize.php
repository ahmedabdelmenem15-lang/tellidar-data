<?php
// Parity helper: JSON list of strings on stdin -> JSON list of [normalize, ftsQuery] on stdout.
declare(strict_types=1);
require dirname(__DIR__, 2) . '/integration/MirrorSource.php';
use Tellidar\Data\MirrorSource;
$in = json_decode((string) stream_get_contents(STDIN), true);
$out = [];
foreach ($in as $s) {
    $out[] = [MirrorSource::normalize($s), MirrorSource::ftsQuery($s)];
}
echo json_encode($out, JSON_UNESCAPED_UNICODE);
