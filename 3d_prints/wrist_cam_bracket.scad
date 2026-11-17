// Wrist camera bracket: Kinova Gen3 Lite 2-finger gripper + Logitech C270 (clip removed)
// All sizes in mm.
//
// Two-piece clamp: a FRONT half (with the camera holder) and a BACK half, joined by 4 x M3 bolts
// (2 on each side). Nothing has to stretch: put both halves around the gripper and tighten.
//
// Coordinates (same as the gripper CAD file):
//   z = 0 at the back face of the gripper (where it meets the last actuator); +z points to the fingertips.
//   The fingers open and close along y. The camera sits on the +x side, 90 degrees away from the fingers.
//
// F5 = quick preview (shows the gripper and camera as transparent ghosts)
// F6 = full render, then File > Export > STL. Ghosts are not exported.
// Set part = "front" or "back" to export one half at a time, or "both".

part = "both";    // "both", "front", "back"

// ===================== MEASURE AND EDIT THESE =====================
// C270 body without the clip
cam_len  = 71;    // long side
cam_h    = 31;    // short side of the front face
cam_d    = 18.5;  // depth, front face to back (without the clip pin)
fit      = 0.2;   // clearance added to each camera size

// Positions along the long side, measured from the END NEAREST THE LENS (look at the front)
lens_u   = 18.5;  // lens centre
pin_u    = 29.5;    // clip pin centre (back)   - same side of centre as the lens  (71 - 44.0+3.5)
cable_u  = 55;  // cable exit centre (back) - opposite side from the lens     (71 - 17.5+1.5)
// Clip pin on the back (hollow cylinder, axis along the long side, vertically centred)
pin_len  = 8;     // cylinder length (along the long side)
pin_d    = 6.5;   // cylinder outer diameter
pin_out  = 6.5;   // how far it sticks out of the back (= pin_d when it sits on the surface)
cable_d  = 4;     // cable diameter where it leaves the camera

// Gripper clamp
grip_d   = 66.5;  // gripper cylinder diameter (CAD file: 65.5 to 66). Check the real part.
rubber   = 0.2;   // gap per side for a rubber or foam strip (0 = no strip)
wall     = 4;     // ring wall thickness
ring_z0  = 5;     // ring starts this far from the gripper's back face (keep clear of the joint gap!)
ring_h   = 22;    // ring length along the gripper (gripper cylinder is ~30 long)
gap      = 2;     // gap between the two halves (closes when the bolts are tightened)

// Camera placement
arm_len  = 18;    // distance from the outside of the ring to the camera holder
arm_y    = 23.5;  // arm under the middle of the holder, between the pin recess and the cable slot
flip_cam = false; // mirror the camera layout left/right (false = lens position confirmed correct)
tilt     = 22;    // degrees the camera is tilted toward the gripper axis (try 20 to 25)

// Camera holder
cw    = 2.5;      // side wall thickness
lip   = 3;        // front lip that stops the camera falling out
back_t = pin_out + 2.5;   // back wall thick enough to hide the clip pin in a recess

// Bolts (M3; length about 2*ear_t + gap + 2 = M3 x 18 or M3 x 20)
bolt_d = 3.4;     // M3 clearance hole
nut_af = 5.7;     // M3 nut width across flats + clearance
ear_len = 10;     // how far the bolt ears stick out past the ring (along y)
ear_t   = 7;      // thickness of each ear (along x)

// Curved fillets (radius of the rounded inside corners)
fillet_r = 5;     // handle <-> ring
holder_fil_r = 3; // handle <-> camera holder (must fit between the handle and the pin / cable slots)
ear_fil_r = 2.5;  // bolt ears <-> ring (keep <= 2.5 so the bolt heads / nuts still sit flat)

show_gripper = true;  // ghost in preview only
show_camera  = true;  // ghost in preview only
// relative to this file (3d_prints/ sits next to src/)
gripper_stl = "../src/ros2_kortex/kortex_description/grippers/gen3_lite_2f/meshes/gripper_base_link.STL";
// ==================================================================

$fn = 96;
r_in  = grip_d/2 + rubber;
r_out = r_in + wall;
bolt_y = r_out + ear_len/2;
bolt_z = [ring_z0 + ring_h*0.27, ring_z0 + ring_h*0.73];

// Curved fillet trick: grow the outline by r, then shrink it by r.
// Outside corners stay the same; every inside corner gets filled with an arc of radius r.
module fillet2d(r) { offset(r=-r) offset(delta=r) children(); }

// ---------- one half ring (on the +x side) with ears on both sides ----------
module half_ring_2d() {
    intersection() {
        circle(r=r_out);
        translate([gap/2, -r_out-1]) square([r_out+2, 2*r_out+2]);
    }
    for (s=[-1,1]) translate([gap/2, s>0 ? r_in : -(r_out+ear_len)]) square([ear_t, r_out+ear_len-r_in]);
}
module half_ring() {
    difference() {
        // curved fillets where the ears meet the ring
        translate([0,0,ring_z0]) linear_extrude(ring_h) intersection() {
            fillet2d(ear_fil_r) half_ring_2d();
            translate([gap/2, -200]) square([400, 400]);   // keep the split face flat
        }
        translate([0,0,ring_z0-1]) cylinder(r=r_in, h=ring_h+2);
        for (s=[-1,1], zz=bolt_z) translate([0, s*bolt_y, zz]) rotate([0,90,0])
            cylinder(d=bolt_d, h=3*ear_t, center=true);
    }
}
module nut_traps() {   // on the outer face of the back half's ears
    for (s=[-1,1], zz=bolt_z) translate([-(gap/2+ear_t)-1, s*bolt_y, zz]) rotate([0,90,0])
        rotate([0,0,30]) cylinder(d=nut_af/cos(30), h=3.5, $fn=6);
}

// ---------- brace (the "handle" from ring to camera holder) ----------
// One smooth wedge: hull of the ring section and the holder's back wall. It acts as a fillet on
// both joints and never sticks out behind the holder. Inside parts are trimmed by the
// gripper-cylinder cut and the camera-pocket cut.
arm_w = 14;       // brace width (along y); leaves ~4 mm each side for the fillets before the pin / cable slots

// ---------- camera holder ----------
// Local frame: camera looks along +z, back wall at z=0, long side along y.
// The LENS is placed at y=0 (centred between the fingers).
// Open on the +x side (away from the gripper): slide the camera in, the clip pin drops into its
// slot and locks the position, then two zip ties hold it.
in_x = cam_h + fit;  in_y = cam_len + fit;  in_z = cam_d + fit;
box_x = in_x + cw;   box_y = in_y + 2*cw;   box_z = back_t + in_z + cw;
y0   = -lens_u - fit/2;          // camera's lens-end inside face (y)
yc   = y0 + in_y/2;               // pocket centre (y)
xmid = cw + in_x/2;               // camera centre line (x); lens / pin / cable are vertically centred
module holder() {
    difference() {
        translate([0, yc-box_y/2, 0]) cube([box_x, box_y, box_z]);
        holder_cuts();
    }
}
// Everything that must stay empty (also cut out of the arm and brace)
module holder_cuts() {
    union() {
        // camera pocket (open toward +x)
        translate([cw, y0, back_t]) cube([in_x+1, in_y, in_z]);
        // front opening: lip on the 3 closed sides
        translate([cw+lip, y0+lip, box_z-cw-1]) cube([in_x-lip+1, in_y-2*lip, cw+2]);
        // clip pin recess in the back wall, running the full height (edge to edge)
        translate([-1, y0+pin_u-pin_len/2-0.6, back_t-pin_out-0.5])
            cube([box_x+2, pin_len+1.2, pin_out+1]);
        // cable slot through the back wall, running the full height (edge to edge)
        translate([-1, y0+cable_u-cable_d/2-0.5, -1])
            cube([box_x+2, cable_d+1, back_t+2]);
        // zip-tie slots through both long walls (two ties wrap around the camera)
        for (yy=[y0-cw/2, y0+in_y+cw/2]) translate([xmid-1.5, yy-cw, 0]) {
            translate([0,0,back_t+in_z*0.25]) cube([3, 2*cw, 4]);
            translate([0,0,back_t+in_z*0.65]) cube([3, 2*cw, 4]);
        }
    }
}
module camera_ghost() {
    translate([cw+fit/2, y0+fit/2, back_t+fit/2]) {
        cube([cam_h, cam_len, cam_d]);
        translate([cam_h/2, lens_u, cam_d]) cylinder(d=12, h=2);                       // lens
        translate([cam_h/2, pin_u-pin_len/2, -pin_out+pin_d/2]) rotate([-90,0,0])
            cylinder(d=pin_d, h=pin_len);                                              // clip pin
    }
}

// Put the holder at the end of the arm, tilted toward the gripper axis.
hold_x = r_out + arm_len;
module at_holder() { translate([hold_x, 0, ring_z0]) rotate([0, -tilt, 0]) children(); }
// camera parts: same place, optionally mirrored left/right
module at_cam() { at_holder() if (flip_cam) mirror([0,1,0]) children(); else children(); }
// extra = widen the brace sideways (used to limit the fillets to where the brace really is)
module brace(extra=0) {
    w = arm_w + 2*extra;
    hull() {
        intersection() {
            translate([0,0,ring_z0]) cylinder(r=r_out, h=ring_h);
            translate([gap/2, arm_y-w/2, ring_z0]) cube([r_out, w, ring_h]);
        }
        at_holder() translate([0, arm_y-w/2, 0]) cube([box_x, w, cw]);
    }
}

// Curved fillets on both sides of the brace:
//  1. brace <-> ring  : rounded inside corner seen from the top (both surfaces are vertical)
//  2. brace <-> holder: rounded inside corner against the holder's side wall
// Each is a filleted 2D outline extruded, then clipped to the (widened) brace so it only
// fills the corners and nothing else.
hold_yc = flip_cam ? -yc : yc;      // holder centre in world y
module brace_fillets() {
    intersection() {
        union() {
            // 1. ring corner
            translate([0,0,ring_z0]) linear_extrude(ring_h) fillet2d(fillet_r) {
                circle(r=r_out);
                translate([gap/2, arm_y-arm_w/2]) square([r_out+fillet_r+2-gap/2, arm_w]);
            }
            // 2. holder corner (in the holder's tilted frame)
            intersection() {
                at_holder() linear_extrude(box_z) fillet2d(holder_fil_r) {
                    translate([0, hold_yc-box_y/2]) square([box_x, box_y]);
                    translate([-holder_fil_r-2, arm_y-arm_w/2]) square([holder_fil_r+2, arm_w]);
                }
                brace(extra=holder_fil_r);
            }
        }
        brace(extra=fillet_r);
    }
}
// Volumes that must stay empty beside the holder: the pin recess and cable slot, continued
// past the holder's side wall toward the gripper (used by check_clearance.scad)
module slot_paths() {
    translate([-8, y0+pin_u-pin_len/2-0.6, back_t-pin_out-0.5]) cube([8, pin_len+1.2, pin_out+1]);
    translate([-8, y0+cable_u-cable_d/2-0.5, -1]) cube([8, cable_d+1, back_t+2]);
}

// ---------- the two parts ----------
module front_half() {
    difference() {
        union() { half_ring(); brace(); brace_fillets(); at_cam() holder(); }
        translate([0,0,-1]) cylinder(r=r_in, h=200);   // keep the gripper cylinder free
        at_cam() holder_cuts();                     // keep the camera pocket / pin / cable free
        for (s=[-1,1], zz=bolt_z) translate([0, s*bolt_y, zz]) rotate([0,90,0])
            cylinder(d=bolt_d, h=3*ear_t, center=true);
    }
}
module back_half() {
    difference() { mirror([1,0,0]) half_ring(); nut_traps(); }
}

if (part == "both" || part == "front") front_half();
if (part == "both" || part == "back")  back_half();

if (show_gripper) %scale(1000) import(gripper_stl);
if (show_camera)  %at_cam() camera_ghost();

lens = [hold_x + xmid*cos(tilt) - box_z*sin(tilt), 0, ring_z0 + xmid*sin(tilt) + box_z*cos(tilt)];
echo(str("lens at x=", lens[0], " z=", lens[2], "  -> distance to fingertips (z=130): ",
         norm([lens[0], 130-lens[2]])));
echo(str("bolts: 4 x M3 x ", ceil((2*ear_t+gap+2)/2)*2, " (or M3 x 20) + 4 nuts"));
