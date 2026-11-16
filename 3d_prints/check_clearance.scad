use <wrist_cam_bracket.scad>
// cam: camera body+pin | cable: 30 mm cable path | behind: anything behind the holder's back face
// heads: M3 bolt heads (6 mm) on the front ears | nuts: nut area on the back ears
what = "cam";
if (what=="nuts") intersection() {
    back_half();
    for (s=[-1,1], zz=[5+22*0.27, 5+22*0.73]) translate([-1-7-6, s*(33.5+4+5), zz]) rotate([0,90,0]) cylinder(d=6.6, h=6);
}
else intersection() {
    front_half();
    if (what=="cam") at_cam() camera_ghost();
    if (what=="cable") at_cam() translate([2.5+0.2+15.5, -18.5+55.5, -30]) cylinder(d=4, h=30+9);
    if (what=="slots") at_cam() slot_paths();
    if (what=="behind") at_holder() translate([0, -60, -40]) cube([60, 120, 40]);
    if (what=="heads") for (s=[-1,1], zz=[5+22*0.27, 5+22*0.73]) translate([1+7, s*(33.5+4+5), zz]) rotate([0,90,0]) cylinder(d=6, h=4);
}
